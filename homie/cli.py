"""CLI interface for Homie Compute."""

import os
import sys
import time
from pathlib import Path

import click
from rich.console import Console

from typing import Optional

from . import __version__
from .compat import safe_console_output
from .client import Client
from .config import HomieConfig, get_or_create_config, homie_dir, save_config
from .discovery import Discovery, Peer
from .scheduler import PeerSource, read_peer_cache, static_peer_addresses

safe_console_output()

from .ui import (
    LiveDashboard,
    console,
    create_history_table,
    print_history_summary,
    print_peers_table,
)
from .utils import get_local_ip
from .worker import Worker


@click.group(context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100})
@click.version_option(version=__version__)
def cli():
    """🏠 Homie: run your code on your friends' idle machines.

    \b
    Start here:
      homie setup      set your name and group secret
      homie up         share this machine (leave it running)
      homie run x.py   run x.py on the best free machine

    Run 'homie COMMAND --help' for a command's options and examples.
    """
    pass


# ============================================================================
# Environment Management Commands
# ============================================================================

@cli.group()
def env():
    """Manage execution environments (Docker images)."""
    pass


@env.command("create")
@click.argument("name")
@click.argument("image")
def env_create(name: str, image: str):
    """Create a named environment.

    Example: homie env create ml pytorch/pytorch:latest
    """
    config = get_or_create_config()
    config.envs[name] = image
    save_config(config)
    console.print(f"[green]✓[/] Created env '[cyan]{name}[/]' → {image}")


@env.command("list")
def env_list():
    """List all environments."""
    config = get_or_create_config()
    if not config.envs:
        console.print("[dim]No environments configured[/]")
        console.print("Create one with: [bold]homie env create <name> <image>[/]")
        return

    console.print("[bold]Environments:[/]")
    for name, image in config.envs.items():
        default_marker = " [dim](default)[/]" if name == config.default_env else ""
        console.print(f"  [cyan]{name}[/]: {image}{default_marker}")


@env.command("default")
@click.argument("name")
def env_default(name: str):
    """Set the default environment."""
    config = get_or_create_config()
    if name not in config.envs:
        console.print(f"[red]Env '{name}' not found[/]")
        console.print("Available envs:", ", ".join(config.envs.keys()) or "(none)")
        sys.exit(1)
    config.default_env = name
    save_config(config)
    console.print(f"[green]✓[/] Default env set to '[cyan]{name}[/]'")


@env.command("remove")
@click.argument("name")
def env_remove(name: str):
    """Remove an environment."""
    config = get_or_create_config()
    if name not in config.envs:
        console.print(f"[yellow]Env '{name}' not found[/]")
        return
    if name == config.default_env:
        console.print(f"[yellow]Warning:[/] Removing default env. Set a new default with 'homie env default <name>'")
    del config.envs[name]
    save_config(config)
    console.print(f"[green]✓[/] Removed env '[cyan]{name}[/]'")


# ============================================================================
# Main Commands
# ============================================================================

@cli.command()
@click.option("--name", "-n", default=None, help="Your display name")
def up(name: str):
    """Start the Homie daemon (discovery + worker).

    Ctrl+C stops it gracefully: running jobs get time to save a checkpoint
    and continue on another peer. Press Ctrl+C twice to stop immediately.
    """
    config = get_or_create_config()

    if name:
        config.name = name
        save_config(config)

    worker = Worker(config)
    console.print("[dim]Checking Docker and GPUs...[/]")
    worker.probe()
    docker_ok, gpu_ok = bool(worker.docker_ok), bool(worker.gpu_ok)
    if not docker_ok and not config.allow_native_runs:
        console.print("[yellow]Docker isn't reachable, so this machine can't run friends' jobs.[/] "
                      "[dim]Run 'homie doctor' to see why.[/]")

    def on_peer_joined(peer: Peer):
        dashboard.add_event(f"[green]{peer.name}[/] joined ({peer.ip})")

    def on_peer_left(peer: Peer):
        dashboard.add_event(f"[red]{peer.name}[/] left")

    def on_status_changed(status: str):
        discovery.set_status(status)

    discovery = Discovery(
        config,
        on_peer_joined=on_peer_joined,
        on_peer_left=on_peer_left,
        info_fn=worker.status_info,
    )
    worker.on_status_changed = on_status_changed
    worker.on_job_started = lambda job: dashboard.add_event(f"[yellow]{job.sender}[/] started {job.entry}")
    worker.on_job_completed = lambda r: dashboard.add_event(
        f"job {r.job_id} " + ("[green]finished[/]" if r.ok else f"[red]ended[/] ({r.error_code or r.exit_code})")
    )

    # Created before the worker starts: its callbacks write to the dashboard
    dashboard = LiveDashboard(config.name, discovery, worker, docker_ok, gpu_ok)
    discovery.start()
    worker.start()
    dashboard.run()

    console.print("\n[dim]Shutting down...[/]")
    try:
        worker.drain(on_progress=lambda m: console.print(f"[yellow]{m}[/]"))
    except KeyboardInterrupt:
        console.print("[red]Stopping jobs immediately[/]")
        for state in worker.get_running_jobs():
            worker.kill_job(state.job.job_id)
    discovery.stop()
    worker.stop()


@cli.command()
@click.option("--name", "-n", default=None, help="Name to announce (saved to config)")
@click.option("--port", type=int, default=None, help="Worker port (saved to config)")
@click.option("--no-discovery", is_flag=True, help="Don't broadcast; peers reach this machine via HOMIE_STATIC_PEERS")
def serve(name: Optional[str], port: Optional[int], no_discovery: bool):
    """Run the worker without the dashboard (servers, cloud GPUs, systemd).

    SIGTERM or Ctrl+C stops it gracefully, like 'homie up'.
    """
    import signal
    import threading

    config = get_or_create_config()
    if name or port:
        if name:
            config.name = name
        if port:
            config.worker_port = port
        save_config(config)

    log_lock = threading.Lock()

    def log(msg: str) -> None:
        with log_lock:
            sys.stdout.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
            sys.stdout.flush()

    worker = Worker(config)
    worker.probe()
    worker.on_job_started = lambda job: log(f"job {job.job_id} from {job.sender}: {job.entry} (attempt {job.attempt}, {job.runtime})")
    worker.on_job_completed = lambda r: log(
        f"job {r.job_id} ended: exit {r.exit_code}" + (f", {r.error_code}: {r.error}" if r.error_code else "")
    )
    discovery = None
    if not no_discovery:
        discovery = Discovery(config, info_fn=worker.status_info,
                              on_peer_joined=lambda p: log(f"peer {p.name} joined ({p.ip})"),
                              on_peer_left=lambda p: log(f"peer {p.name} left"))
        worker.on_status_changed = discovery.set_status
        discovery.start()
    worker.start()
    info = worker.status_info()
    if worker.gpu_ok:
        gpu = f"{info['gpu_name']} via Docker"
    elif config.allow_native_runs and info["accelerator"]:
        gpu = f"{info['gpu_name']} (native runs)"
    else:
        gpu = "no GPU shared"
    log(f"{config.name} serving on port {config.worker_port} (docker: {'yes' if worker.docker_ok else 'no'}, {gpu})")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while not stop.wait(1.0):
            if discovery:
                discovery.write_peer_cache()
    except KeyboardInterrupt:
        pass
    log("shutting down")
    worker.drain(on_progress=log)
    if discovery:
        discovery.stop()
    worker.stop()
    log("stopped")


@cli.command()
def down():
    """Stop the Homie daemon."""
    # For now, just print instructions since we're not daemonizing
    console.print("[yellow]Use Ctrl+C to stop the daemon running in another terminal.[/]")


def _find_peers(config, wait: int = 3) -> list:
    """Peers from a running daemon, HOMIE_STATIC_PEERS, or a short discovery scan."""
    if read_peer_cache() is None and static_peer_addresses() is None:
        console.print(f"[dim]Discovering peers for {wait} seconds... (faster with 'homie up' running)[/]")
    source = PeerSource(config)
    try:
        peers = source.peers()
        if read_peer_cache() is None and static_peer_addresses() is None and wait > 3:
            time.sleep(wait - 3)
            peers = source.peers()
        return peers
    finally:
        source.close()


@cli.command()
@click.option("--wait", "-w", default=3, help="Seconds to wait for discovery")
def peers(wait: int):
    """List all peers on the network."""
    config = get_or_create_config()
    peer_list = _find_peers(config, wait)
    console.print()
    print_peers_table(peer_list)


# ============================================================================
# Running things
# ============================================================================

def _run_options(f):
    """Options shared by `run` and `map`."""
    options = [
        click.option("--gpu", is_flag=True, help="Needs a GPU (NVIDIA through Docker unless --gpu-type says otherwise)"),
        click.option("--gpu-type", type=click.Choice(["cuda", "mps", "any"]), default="cuda", show_default=True,
                     help="cuda: NVIDIA in Docker; mps: Apple GPU (native runs); any: either"),
        click.option("--gpu-mem", type=float, default=0.0, help="GB of free GPU memory needed"),
        click.option("--data", "-d", "data", default=None, type=click.Path(exists=True),
                     help="Folder or file mounted read-only at $HOMIE_DATA_DIR (sent once per peer)"),
        click.option("--net", is_flag=True, help="Needs internet access (only peers that allow it)"),
        click.option("--peer", "-p", default=None, help="Run only on this peer"),
        click.option("--env", "-e", "env_name", default=None, help="Use named environment"),
        click.option("--image", "-i", default=None, help="Base Docker image (overrides --env)"),
        click.option("--file", "-f", "files", multiple=True, help="Also send this file/folder (even if ignored)"),
        click.option("--no-deps", is_flag=True, help="Don't install requirements.txt / pyproject dependencies"),
        click.option("--retries", default=0, help="Retry this many times if the script fails"),
        click.option("--queue-timeout", default=0, help="Give up if no peer is free for this many seconds (0 = wait)"),
        click.option("--lost-after", default=90, help="Seconds a peer may be unreachable before resuming elsewhere"),
        click.option("--quiet-build", is_flag=True, help="Hide dependency install output"),
    ]
    for opt in reversed(options):
        f = opt(f)
    return f


def _launch_options(args, **kw) -> "LaunchOptions":
    from .launch import LaunchOptions
    return LaunchOptions(
        args=list(args), gpu=kw["gpu"] or kw["gpu_type"] != "cuda",
        gpu_type=kw["gpu_type"], gpu_mem=kw["gpu_mem"], data=kw["data"], network=kw["net"],
        image=kw["image"], env_name=kw["env_name"], peer=kw["peer"], files=list(kw["files"]),
        no_deps=kw["no_deps"], retries=kw["retries"], queue_timeout=kw["queue_timeout"],
        lost_after=kw["lost_after"],
    )


@cli.command(context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
@click.argument("script", type=click.Path(exists=True))
@_run_options
@click.option("--detach", is_flag=True, help="Start it and return; follow later with 'homie logs'")
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def run(script: str, args: tuple, detach: bool, quiet_build: bool, **kw):
    """Run a script on the best free peer.

    Ships the script's project (respecting .gitignore / .homieignore),
    installs its requirements.txt in a cached environment, streams output,
    and saves files the script writes back into your project. Anything the
    script writes to $HOMIE_CHECKPOINT_DIR is copied to you as it's saved; if
    the peer goes away, the run continues elsewhere from there.

    Homie's options go before the script; everything after it goes to the script.

    \b
    Examples:
        homie run train.py                       # CPU, best free peer
        homie run --gpu train.py --epochs 10     # --epochs 10 goes to train.py
        homie run --gpu --data ./data train.py   # data at $HOMIE_DATA_DIR
        homie run --gpu --detach train.py        # don't wait; see 'homie runs'
    """
    from .follow import follow
    from .launch import LaunchError, prepare, start, summary

    config = get_or_create_config()
    try:
        spec = prepare(config, script, _launch_options(args, **kw), say=console.print)
    except LaunchError as e:
        console.print(f"[red]{e}[/]")
        sys.exit(1)

    start(spec)
    console.print(f"[bold]Run [cyan]{spec.run_id}[/][/]  [dim]{summary(spec)}[/]")
    if detach:
        console.print(f"[dim]Running in the background. Follow: homie logs {spec.run_id} · Stop: homie kill {spec.run_id}[/]")
        return
    _follow_or_detach([spec.run_id], not quiet_build)


def _follow_or_detach(run_ids: list[str], show_build: bool = True, from_start: bool = True) -> None:
    from .follow import follow
    try:
        code = follow(run_ids, show_build=show_build, from_start=from_start)
    except KeyboardInterrupt:
        ids = " ".join(run_ids) if len(run_ids) <= 3 else f"{run_ids[0]} ..."
        console.print(
            f"\n[yellow]Stopped following; the run keeps going.[/] "
            f"[dim]Follow: homie logs {run_ids[0]} · Stop: homie kill {ids}[/]"
        )
        sys.exit(130)
    sys.exit(code)


@cli.command("map", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
@click.argument("script", type=click.Path(exists=True))
@_run_options
@click.option("--shards", "-n", type=int, default=0, help="Run N copies with HOMIE_SHARD_INDEX / HOMIE_SHARD_COUNT set")
@click.option("--args-file", type=click.Path(exists=True), help="One run per line; each line is that run's arguments")
@click.option("--detach", is_flag=True, help="Start them and return")
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def map_cmd(script: str, shards: int, args_file: str, detach: bool, args: tuple, quiet_build: bool, **kw):
    """Run many copies of a script across peers (sweeps, sharded work).

    \b
    Examples:
        homie map embed.py --shards 8              # each reads $HOMIE_SHARD_INDEX
        homie map train.py --args-file sweep.txt   # sweep.txt: "--lr 0.1", "--lr 0.01", ...
    """
    import shlex
    from .jobs import new_id
    from .launch import LaunchError, prepare, start

    if bool(shards) == bool(args_file):
        console.print("[red]Give exactly one of --shards N or --args-file FILE[/]")
        sys.exit(1)
    if args_file:
        lines = [l.strip() for l in Path(args_file).read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
        variants = [list(args) + shlex.split(l) for l in lines]
    else:
        variants = [list(args)] * shards
    if not variants:
        console.print("[red]Nothing to run[/]")
        sys.exit(1)

    config = get_or_create_config()
    group = new_id()
    run_ids = []
    n = len(variants)
    for i, variant in enumerate(variants):
        opts = _launch_options(variant, **kw)
        opts.group = group
        opts.label = f"{i + 1}/{n}"
        opts.environment = {"HOMIE_SHARD_INDEX": str(i), "HOMIE_SHARD_COUNT": str(n)}
        try:
            spec = prepare(config, script, opts, say=console.print if i == 0 else (lambda _: None))
        except LaunchError as e:
            console.print(f"[red]{e}[/]")
            sys.exit(1)
        start(spec)
        run_ids.append(spec.run_id)
    console.print(f"[bold]Started {n} runs[/] [dim](group {group}): {' '.join(run_ids)}[/]")
    if detach:
        console.print("[dim]See them with: homie runs[/]")
        return
    _follow_or_detach(run_ids, not quiet_build)


@cli.command()
@click.argument("run_id")
@click.option("--no-follow", is_flag=True, help="Print what's there and exit")
@click.option("--quiet-build", is_flag=True, help="Hide dependency install output")
def logs(run_id: str, no_follow: bool, quiet_build: bool):
    """Show a run's output (and keep following it while it runs)."""
    from .follow import _Printer, _render, print_end
    from .runs import RunSpec, RunState, read_events, resolve_run

    rid = resolve_run(run_id)
    if not rid:
        console.print(f"[red]No run matching '{run_id}' (see 'homie runs')[/]")
        sys.exit(1)
    if not no_follow:
        _follow_or_detach([rid], not quiet_build)
    events, _ = read_events(rid)
    p = _Printer()
    for e in events:
        end = _render(e, p, not quiet_build)
        if end:
            print_end(RunSpec.load(rid), RunState.load(rid), end)
    p.flush()


@cli.command()
@click.argument("run_id")
@click.option("--peer", "-p", default=None, hidden=True)
@click.option("--wait", "-w", default=3, hidden=True)
@click.pass_context
def attach(ctx, run_id: str, peer: str, wait: int):
    """Follow a run you started (same as 'homie logs')."""
    ctx.invoke(logs, run_id=run_id, no_follow=False, quiet_build=False)


@cli.command()
@click.option("--all", "-a", "show_all", is_flag=True, help="Include old finished runs")
@click.option("--limit", "-n", default=20, help="How many to show")
def runs(show_all: bool, limit: int):
    """List your runs."""
    from rich.table import Table
    from .follow import ckpt_summary, status_line
    from .runs import list_runs

    items = list_runs()
    if not show_all:
        cutoff = time.time() - 7 * 86400
        items = [(s, st) for s, st in items if not (st and st.terminal and s.created < cutoff)]
    items = items[:limit]
    if not items:
        console.print("[dim]No runs yet. Start one with: homie run script.py[/]")
        return
    table = Table(box=None, header_style="bold cyan")
    for col in ("RUN", "SCRIPT", "STATUS", "PEER", "TRY", "CKPTS", "AGE", "DETAIL"):
        table.add_column(col, overflow="fold" if col == "DETAIL" else "ellipsis", no_wrap=col != "DETAIL")
    for spec, state in items:
        status, detail = status_line(spec, state)
        age = time.time() - spec.created
        age_s = f"{int(age // 60)}m" if age < 3600 else (f"{int(age // 3600)}h" if age < 86400 else f"{int(age // 86400)}d")
        script = spec.script + (f" {' '.join(spec.args)}" if spec.args else "")
        table.add_row(
            spec.run_id + (f" [dim]{spec.label}[/]" if spec.label else ""),
            script[:40],
            status,
            (state.peer if state else None) or "-",
            str(state.attempt if state else 1),
            ckpt_summary(state),
            age_s,
            f"[dim]{detail}[/]" if detail else "",
        )
    console.print(table)


@cli.command()
@click.argument("run_id")
def resume(run_id: str):
    """Restart a run's background process (e.g. after a reboot) and follow it."""
    from .runs import RunState, resolve_run, spawn_supervisor, supervisor_alive

    rid = resolve_run(run_id)
    if not rid:
        console.print(f"[red]No run matching '{run_id}'[/]")
        sys.exit(1)
    state = RunState.load(rid)
    if state and state.terminal:
        console.print(f"[yellow]Run {rid} already {state.status}[/]")
        return
    if not supervisor_alive(state):
        spawn_supervisor(rid)
        console.print(f"[green]✓[/] Resumed run {rid}")
    _follow_or_detach([rid], from_start=False)


@cli.command()
@click.argument("run_id")
@click.argument("dest", required=False)
def pull(run_id: str, dest: Optional[str]):
    """Copy a run's checkpoints to DEST (default ./checkpoints-<run>)."""
    import shutil
    from .runs import resolve_run, run_dir

    rid = resolve_run(run_id)
    if not rid:
        console.print(f"[red]No run matching '{run_id}'[/]")
        sys.exit(1)
    src = run_dir(rid) / "checkpoints"
    files = [p for p in src.rglob("*") if p.is_file()] if src.exists() else []
    if not files:
        console.print(f"[yellow]Run {rid} has no checkpoints[/]")
        return
    target = Path(dest or f"checkpoints-{rid}")
    shutil.copytree(src, target, dirs_exist_ok=True)
    console.print(f"[green]✓[/] Copied {len(files)} file(s) to {target}")


@cli.command()
@click.option("--peer", "-p", default=None, help="Query specific peer (by name)")
@click.option("--wait", "-w", default=3, help="Seconds to wait for peer discovery")
def ps(peer: str, wait: int):
    """List jobs running on peers."""
    config = get_or_create_config()
    peer_list = _find_peers(config, wait)
    if not peer_list:
        console.print("[yellow]No peers found[/]")
        return
    if peer:
        peer_list = [p for p in peer_list if p.name == peer]
        if not peer_list:
            console.print(f"[red]Peer '{peer}' not found[/]")
            return

    client = Client(config)
    total_jobs = 0
    for p in peer_list:
        jobs = client.list_jobs(p)
        if jobs is None:
            console.print(f"[dim]{p.name}:[/] [red]connection failed[/]")
            continue
        if not jobs:
            console.print(f"[dim]{p.name}:[/] no jobs")
            continue
        console.print(f"[bold]{p.name}[/]:")
        for job in jobs:
            start_time = job.get("start_time", 0)
            elapsed = time.time() - start_time if start_time else 0
            elapsed_str = f"{int(elapsed)}s" if elapsed < 60 else f"{int(elapsed / 60)}m{int(elapsed % 60)}s"
            tag = "" if job.get("status") == "running" else "  [dim]finished[/]"
            console.print(
                f"  [cyan]{job.get('job_id', '?')}[/]  {job.get('filename', '?')}  "
                f"from [green]{job.get('sender', '?')}[/]  ({elapsed_str}){tag}"
            )
            total_jobs += 1
    if total_jobs == 0:
        console.print("\n[dim]No jobs currently running on any peer[/]")


@cli.command()
@click.argument("run_ids", nargs=-1, required=True)
@click.option("--local", "-l", is_flag=True, help="Kill a job running on this machine (as plug)")
def kill(run_ids: tuple, local: bool):
    """Stop runs you started (or, with --local, a job running on your machine)."""
    from .runs import RunState, request_cancel, resolve_run, supervisor_alive

    if local:
        from .container import ContainerExecutor
        executor = ContainerExecutor()
        for rid in run_ids:
            if executor.kill_job(rid):
                console.print(f"[green]✓[/] Killed local job [cyan]{rid}[/]")
            else:
                console.print(f"[yellow]Job {rid} not found locally[/] [dim](native runs stop with 'homie up')[/]")
        return

    config = get_or_create_config()
    for raw in run_ids:
        rid = resolve_run(raw)
        if not rid:
            console.print(f"[red]No run matching '{raw}'[/]")
            continue
        state = RunState.load(rid)
        if state and state.terminal:
            console.print(f"[dim]Run {rid} already {state.status}[/]")
            continue
        request_cancel(rid)
        if not supervisor_alive(state):
            # Nobody is watching the run: stop its job directly
            if state and state.job_id and state.peer_ip:
                from .scheduler import Peer as _P
                Client(config).kill_job(_P(name=state.peer, ip=state.peer_ip, port=state.peer_port),
                                        state.job_id, state.job_token or "")
            if state:
                state.status, state.error, state.finished = "killed", "Killed", time.time()
                state.save()
            console.print(f"[green]✓[/] Killed run [cyan]{rid}[/]")
            continue
        deadline = time.time() + 20
        while time.time() < deadline:
            state = RunState.load(rid)
            if state and state.terminal:
                break
            time.sleep(0.5)
        if state and state.terminal:
            console.print(f"[green]✓[/] Killed run [cyan]{rid}[/]")
        else:
            console.print(f"[yellow]Asked run {rid} to stop; its peer hasn't confirmed yet[/]")


@cli.command()
@click.option("--cpu", type=float, help="Set CPU core limit (e.g., 2.0)")
@click.option("--memory", type=str, help="Set memory limit (e.g., 4g, 8g)")
@click.option("--timeout", type=int, help="Set job timeout in seconds (0 = no limit)")
@click.option("--max-jobs", type=int, help="Max jobs this machine runs at once")
@click.option("--pids", type=int, help="Max processes/threads per job")
@click.option("--allow-builds/--no-builds", default=None, help="Build dependency environments for jobs (pip, with internet)")
@click.option("--allow-network/--no-network", default=None, help="Let jobs that ask for --net reach the internet")
@click.option("--allow-native/--no-native", default=None,
              help="Run jobs outside Docker (needed to share an Apple GPU). No sandbox: trusted friends only")
@click.option("--cache-gb", type=float, help="Disk for cached code/data/checkpoints")
@click.option("--grace", type=int, help="Seconds a job gets to save before shutdown stops it")
def config(cpu: float, memory: str, timeout: int, max_jobs: int, pids: int, allow_builds, allow_network,
           allow_native, cache_gb: float, grace: int):
    """Show or update configuration."""
    cfg = get_or_create_config()
    changed = False
    for value, attr, label in (
        (allow_builds, "allow_builds", "Dependency builds"),
        (allow_network, "allow_network_jobs", "Internet access for --net jobs"),
        (allow_native, "allow_native_runs", "Native (non-Docker) runs"),
    ):
        if value is not None:
            setattr(cfg, attr, value)
            changed = True
            console.print(f"[green]✓[/] {label} {'allowed' if value else 'off'}")
    if allow_native:
        console.print("[yellow]  Native runs have no sandbox: jobs run as you, with access to your files.[/]")
    if cache_gb is not None:
        cfg.cache_max_gb = cache_gb
        changed = True
        console.print(f"[green]✓[/] Cache limit set to {cache_gb:g} GB")
    if grace is not None:
        cfg.preempt_grace_seconds = grace
        changed = True
        console.print(f"[green]✓[/] Shutdown grace set to {grace}s")

    if cpu is not None:
        cfg.container_cpu_limit = cpu
        changed = True
        console.print(f"[green]✓[/] CPU limit set to {cpu} cores")
    if memory is not None:
        cfg.container_memory_limit = memory
        changed = True
        console.print(f"[green]✓[/] Memory limit set to {memory}")
    if timeout is not None:
        cfg.container_timeout = timeout
        changed = True
        console.print(f"[green]✓[/] Timeout set to {timeout}s" if timeout > 0 else "[green]✓[/] Timeout disabled")
    if max_jobs is not None:
        cfg.max_concurrent_jobs = max(1, max_jobs)
        changed = True
        console.print(f"[green]✓[/] Max concurrent jobs set to {cfg.max_concurrent_jobs}")
    if pids is not None:
        cfg.container_pids_limit = pids
        changed = True
        console.print(f"[green]✓[/] Process limit set to {pids}")

    if changed:
        save_config(cfg)
        console.print()
        console.print("[dim]Restart 'homie up' for changes to take effect[/]")
        console.print()

    console.print("[bold]Current Configuration[/]")
    console.print()
    console.print(f"  [dim]Name:[/]           {cfg.name}")
    console.print(f"  [dim]Discovery Port:[/] {cfg.discovery_port}")
    console.print(f"  [dim]Worker Port:[/]    {cfg.worker_port}")
    console.print(f"  [dim]Group Secret:[/]   {cfg.group_secret[:8]}...")
    console.print()
    console.print(f"  [dim]CPU Limit:[/]        {cfg.container_cpu_limit} cores")
    console.print(f"  [dim]Memory Limit:[/]     {cfg.container_memory_limit}")
    console.print(f"  [dim]Timeout:[/]          {f'{cfg.container_timeout}s' if cfg.container_timeout > 0 else 'none'}")
    console.print(f"  [dim]Max Jobs:[/]         {cfg.max_concurrent_jobs} at once")
    console.print(f"  [dim]Process Limit:[/]    {cfg.container_pids_limit}")
    console.print(f"  [dim]Keep Results:[/]     {cfg.result_retention // 60} min")
    console.print(f"  [dim]Builds:[/]           {'yes' if cfg.allow_builds else 'no'}")
    console.print(f"  [dim]Internet (--net):[/] {'yes' if cfg.allow_network_jobs else 'no'}")
    console.print(f"  [dim]Native runs:[/]      {'yes' if cfg.allow_native_runs else 'no'}")
    console.print(f"  [dim]Cache:[/]            {cfg.cache_max_gb:g} GB")
    console.print(f"  [dim]Shutdown grace:[/]   {cfg.preempt_grace_seconds}s")
    console.print()
    console.print(f"  [dim]Default Env:[/]      {cfg.default_env} ({cfg.envs.get(cfg.default_env, 'not set')})")
    console.print(f"  [dim]Environments:[/]     {len(cfg.envs)} configured")
    console.print()
    console.print(f"[dim]Config file: {homie_dir() / 'config.yaml'}[/]")


@cli.command()
@click.option("--name", default=None, help="Your display name (default: your login name)")
@click.option("--secret", default=None, help="The group secret your friends use (blank: make a new one)")
@click.option("--yes", "-y", is_flag=True, help="Don't ask; use the options and defaults")
def setup(name: str, secret: str, yes: bool):
    """Set your name and group secret, then check this machine.

    Keeps your other settings if you've run it before. Everyone in a group
    must use the same secret: the first person makes one, everyone else
    pastes it in.
    """
    from .config import config_file
    from .compat import default_username

    path = config_file()
    existing = path.exists()
    config = get_or_create_config() if existing else HomieConfig()

    console.print()
    console.print("[bold blue]🏠 Homie Compute Setup[/]")
    console.print()

    if name is None:
        name = config.name if existing else default_username()
        if not yes:
            name = click.prompt("Your display name", default=name)
    if secret is None and not yes:
        hint = "keep the current one" if existing else "make a new one"
        secret = click.prompt(
            f"Group secret from your friends (blank to {hint})", default="", show_default=False
        )
    config.name = name.strip() or default_username()
    made_secret = False
    if secret and secret.strip():
        config.group_secret = secret.strip()
    elif not existing:
        made_secret = True  # HomieConfig() already generated one

    save_config(config)
    console.print(f"[green]✓[/] Saved to {path}")
    if made_secret:
        console.print()
        console.print("[bold]New group secret. Send it to your friends:[/]")
        console.print(f"  [cyan]{config.group_secret}[/]")

    console.print()
    _print_doctor()
    console.print()
    console.print("Run [bold]homie up[/] to share this machine, and [bold]homie peers[/] to see who's online.")


@cli.command()
def doctor():
    """Check that this machine is ready, and show how to fix what isn't."""
    ok = _print_doctor()
    sys.exit(0 if ok else 1)


def _print_doctor() -> bool:
    """Print every check; False if anything is broken."""
    from rich.text import Text
    from .doctor import FAIL, INFO, OK, WARN, run_checks

    console.print("[dim]Checking this machine...[/]")
    marks = {OK: ("✓", "green"), WARN: ("!", "yellow"), FAIL: ("✗", "red"), INFO: ("·", "cyan")}
    checks = run_checks()
    for c in checks:
        mark, color = marks[c.status]
        line = Text(f"  {mark} ", style=color)
        line.append(f"{c.title}: ", style="bold")
        line.append(c.detail)
        console.print(line)
        if c.fix:
            for i, fix_line in enumerate(c.fix.splitlines()):
                console.print(Text(("      → " if i == 0 else "        ") + fix_line, style="dim"))
    return not any(c.status == FAIL for c in checks)


@cli.command()
def whoami():
    """Show your identity."""
    config = get_or_create_config()
    ip = get_local_ip()

    console.print(f"[bold]Name:[/]   {config.name}")
    console.print(f"[bold]IP:[/]     {ip}")
    console.print(f"[bold]Ports:[/]  {config.discovery_port} (discovery), {config.worker_port} (worker)")


@cli.command()
@click.argument("addresses", nargs=-1, required=True)
def add(addresses: tuple):
    """Reach peers directly: Tailscale/VPN IPs or names, or LAN IPs.

    Use it when broadcast can't reach them (Tailscale, another network,
    wifi that blocks it). Takes an IP, a host name such as a Tailscale
    MagicDNS name, and optionally :PORT if they changed discovery_port.
    Only one side needs to add the other, and adding anyone already in a
    group connects you to the rest of it. Works while 'homie up' runs.

    \b
    Examples:
      homie add 100.101.102.103
      homie add bobs-pc            # Tailscale MagicDNS name
      homie add 192.168.1.42 carol-laptop
    """
    import socket as _socket
    from .discovery import parse_address, read_peers_file, write_peers_file

    config = get_or_create_config()
    entries = read_peers_file()
    for entry in addresses:
        try:
            host, _port = parse_address(entry, config.discovery_port)
        except ValueError as e:
            console.print(f"[red]Can't add {entry}: {e}[/]")
            sys.exit(1)
        if entry in entries:
            console.print(f"[yellow]{entry} is already added[/]")
            continue
        entries.append(entry)
        try:
            ip = _socket.gethostbyname(host)
            where = f" ({ip})" if ip != host else ""
            console.print(f"[green]✓[/] Added {entry}{where}")
        except OSError:
            console.print(f"[green]✓[/] Added {entry} [yellow](can't resolve it right now; "
                          "is Tailscale connected?)[/]")
    write_peers_file(entries)
    console.print("[dim]Heartbeats now go to these addresses directly; they'll answer, "
                  "and share the rest of their group. 'homie peers' shows who's reachable.[/]")


@cli.command()
@click.argument("address")
def remove(address: str):
    """Stop reaching a peer directly (undo 'homie add')."""
    from .discovery import read_peers_file, write_peers_file

    entries = read_peers_file()
    if address not in entries:
        console.print(f"[yellow]{address} isn't in your direct peers[/] [dim](see 'homie list-direct')[/]")
        return
    write_peers_file([e for e in entries if e != address])
    console.print(f"[green]✓[/] Removed {address}")


@cli.command("list-direct")
def list_direct():
    """List addresses added with 'homie add'."""
    from .discovery import read_peers_file

    entries = read_peers_file()
    if not entries:
        console.print("[dim]No direct peers. Add one with: homie add <ip-or-name>[/]")
        return
    for e in entries:
        console.print(f"  {e}")


@cli.command()
@click.option("--limit", "-n", default=20, help="Number of jobs to show (default: 20)")
@click.option("--peer", "-p", default=None, help="Filter by peer name")
@click.option("--role", "-r", type=click.Choice(["mooch", "plug"]), help="Filter by role (mooch=sent, plug=ran)")
@click.option("--failed", is_flag=True, help="Show only failed jobs")
@click.option("--success", is_flag=True, help="Show only successful jobs")
@click.option("--since", "-s", default=None, help="Show jobs since (e.g., '1d', '12h', '30m')")
@click.option("--stats", is_flag=True, help="Show summary statistics")
@click.option("--clear", is_flag=True, help="Clear all history")
def history(limit: int, peer: str, role: str, failed: bool, success: bool, since: str, stats: bool, clear: bool):
    """Show job history.

    \b
    Examples:
        homie history                    # Show last 20 jobs
        homie history -n 50              # Show last 50 jobs
        homie history --peer raj         # Jobs involving peer 'raj'
        homie history --role mooch       # Jobs you sent to others
        homie history --role plug        # Jobs others ran on your machine
        homie history --failed           # Only failed jobs
        homie history --since 1d         # Jobs from last day
        homie history --stats            # Show summary statistics
        homie history --clear            # Clear all history
    """
    from .history import clear_history, get_history_stats, read_history
    from rich.panel import Panel

    # Handle clear
    if clear:
        count = clear_history()
        console.print(f"[green]✓[/] Cleared {count} job(s) from history")
        return

    # Parse since parameter
    since_timestamp = None
    if since:
        import re
        match = re.match(r"(\d+)([dhm])", since)
        if match:
            value = int(match.group(1))
            unit = match.group(2)
            if unit == "d":
                since_timestamp = time.time() - (value * 86400)
            elif unit == "h":
                since_timestamp = time.time() - (value * 3600)
            elif unit == "m":
                since_timestamp = time.time() - (value * 60)
        else:
            console.print(f"[red]Invalid --since format. Use: 1d, 12h, 30m[/]")
            return

    # Get statistics
    history_stats = get_history_stats()

    # Show stats if requested
    if stats or history_stats["total_jobs"] == 0:
        print_history_summary(history_stats)
        if history_stats["total_jobs"] == 0:
            console.print("[dim]No jobs in history yet[/]")
            console.print("[dim]Run 'homie run <script>' to execute jobs[/]")
            return
        if stats:
            # If --stats flag, just show stats and exit
            return

    # Read history with filters
    entries = read_history(
        limit=limit,
        role=role,
        peer=peer,
        success_only=success,
        failed_only=failed,
        since=since_timestamp,
    )

    if not entries:
        console.print("[yellow]No jobs found matching filters[/]")
        return

    # Build title with active filters
    title_parts = ["JOB HISTORY"]
    if peer:
        title_parts.append(f"peer={peer}")
    if role:
        title_parts.append(f"role={role}")
    if failed:
        title_parts.append("failed only")
    elif success:
        title_parts.append("success only")
    if since:
        title_parts.append(f"since {since}")

    title = " │ ".join(title_parts)

    # Display history table
    console.print()
    console.print(
        Panel(
            create_history_table(entries, show_role=(role is None)),
            title=f"[bold]{title}[/]",
            subtitle=f"[dim]Showing {len(entries)} of {history_stats['total_jobs']} total jobs[/]",
            border_style="cyan",
        )
    )
    console.print()

    # Show legend
    console.print("[dim]Legend:[/] [cyan]→[/] mooch (sent) │ [green]←[/] plug (ran) │ [yellow]⚡[/] GPU")


if __name__ == "__main__":
    cli()
