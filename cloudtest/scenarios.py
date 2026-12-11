"""The test scenarios: a set of training runs, and the trouble thrown at them.

Each scenario starts runs through the real `homie` CLI, injects failures
through the cluster (preempt, crash, partition), and returns checks (must
hold) and metrics (how well it went).
"""

import json
import random
import re
import shutil
import statistics
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .clusters import Cluster

WORKLOAD = Path(__file__).parent / "workload"


@dataclass
class Profile:
    """How big the work is: tiny CPU runs locally, real GPU training in the cloud."""

    name: str
    model: list
    step_sleep: float
    lost_after: int
    data_mb: float
    short_s: float  # target length of a short run
    long_s: float  # target length of a run that gets interrupted
    ckpt_s: float  # target seconds between checkpoints
    gpu_flags: list = field(default_factory=list)
    sps: float = 10.0  # steps per second, measured by the first scenario

    def steps(self, seconds: float) -> int:
        return max(40, int(self.sps * seconds))

    @property
    def ckpt_every(self) -> int:
        return max(5, int(self.sps * self.ckpt_s))


LOCAL = Profile("local", ["--width", "128", "--depth", "2", "--batch", "64", "--rows", "4096"],
                step_sleep=0.05, lost_after=20, data_mb=20, short_s=15, long_s=60, ckpt_s=3)
CLOUD = Profile("cloud", ["--width", "1024", "--depth", "6", "--batch", "2048", "--rows", "65536"],
                step_sleep=0.0, lost_after=45, data_mb=300, short_s=45, long_s=240, ckpt_s=15,
                gpu_flags=["--gpu"])


@dataclass
class Result:
    name: str
    title: str
    checks: list = field(default_factory=list)  # (description, ok, detail)
    metrics: dict = field(default_factory=dict)
    runs: list = field(default_factory=list)
    error: Optional[str] = None
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None and all(ok for _, ok, _ in self.checks)

    def check(self, description: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((description, bool(ok), detail))
        return bool(ok)


class Ctx:
    def __init__(self, cluster: Cluster, profile: Profile, log: Callable[[str], None]):
        self.cluster = cluster
        self.sender = cluster.sender
        self.p = profile
        self.log = log
        self.proj = cluster.root / "proj"
        if self.proj.exists():
            shutil.rmtree(self.proj)
        shutil.copytree(WORKLOAD, self.proj, ignore=shutil.ignore_patterns("__pycache__", "results"))
        self.down: set[str] = set()

    # ---- starting runs -------------------------------------------------------

    def train_args(self, tag: str, steps: int, *extra: str) -> list[str]:
        return ["--steps", str(steps), "--tag", tag, "--ckpt-every", str(self.p.ckpt_every),
                "--step-sleep", str(self.p.step_sleep), *self.p.model, *extra]

    def homie_opts(self, *extra: str) -> list[str]:
        return [*self.p.gpu_flags, "--lost-after", str(self.p.lost_after), "--quiet-build", *extra]

    def run(self, tag: str, steps: int, *train_extra: str, opts: tuple = ()) -> str:
        args = [o for o in self.homie_opts(*opts) if o != "--quiet-build"]
        return self.sender.start_run(*args, "train.py", *self.train_args(tag, steps, *train_extra), cwd=self.proj)

    def map(self, lines: list[str], steps: int, opts: tuple = ()) -> list[str]:
        f = self.cluster.root / f"args-{time.time():.0f}-{random.randint(0, 9999)}.txt"
        f.write_text("\n".join(lines) + "\n")
        args = [o for o in self.homie_opts(*opts) if o != "--quiet-build"]
        return self.sender.start_map("--args-file", str(f), *args, "train.py",
                                     *self.train_args("x", steps)[:2], *self.train_args("x", steps)[4:], cwd=self.proj)

    # ---- reading runs ----------------------------------------------------------

    def wait(self, rid: str, timeout: float) -> dict:
        return self.sender.wait_done(rid, timeout, extra=self._worker_logs)

    def _worker_logs(self) -> str:
        out = ""
        for log in sorted(self.cluster.root.glob("*.log")):
            out += f"\n--- {log.name} ---\n{log.read_text()[-1500:]}"
        return out

    def events(self, rid: str, kind: Optional[str] = None) -> list[dict]:
        ev = self.sender.events(rid)
        return [e for e in ev if e.get("k") == kind] if kind else ev

    def steps_seen(self, rid: str) -> list[int]:
        return [int(s) for s in re.findall(r"step (\d+) loss", self.sender.output(rid))]

    def resumed_from(self, rid: str) -> Optional[int]:
        m = re.findall(r"resumed from step (\d+)", self.sender.output(rid))
        return int(m[-1]) if m else None

    def metrics_file(self, tag: str) -> Optional[dict]:
        f = self.proj / "results" / f"metrics-{tag}.json"
        try:
            return json.loads(f.read_text())
        except (OSError, ValueError):
            return None

    def timing(self, rid: str) -> dict:
        """Queue/start/run timings and bytes moved, from a run's event log."""
        spec = self.sender.spec(rid)
        ev = self.events(rid)
        created = spec.get("created", ev[0]["t"] if ev else time.time())
        starts = [e["t"] for e in ev if e["k"] == "start"]
        builds = [e["t"] for e in ev if e["k"] == "build"]
        end = next((e for e in ev if e["k"] == "end"), None)
        out = {
            "to_first_start_s": round(starts[0] - created, 1) if starts else None,
            "build_s": round(starts[0] - builds[0], 1) if builds and starts else 0.0,
            "upload_mb": round(sum(e.get("upload_bytes", 0) for e in ev) / 1e6, 2),
            "attempts": len(starts),
            "checkpoints_synced": len([e for e in ev if e["k"] == "ckpt"]),
        }
        if end:
            out["wall_s"] = round(end["t"] - created, 1)
        return out

    def current_peer(self, rid: str) -> Optional[str]:
        st = self.sender.state(rid)
        return st.get("peer") if st.get("status") == "running" else None

    def wait_progress(self, rid: str, step: int, timeout: float) -> str:
        """Wait until the run is past `step` with at least one checkpoint copied back; returns its peer."""
        def ready():
            peer = self.current_peer(rid)
            seen = self.steps_seen(rid)
            synced = self.events(rid, "ckpt")
            return peer if peer and seen and seen[-1] >= step and synced else None
        return self.sender.wait_for(ready, timeout, f"run {rid} to pass step {step}", rid, self._worker_logs)

    def ensure_all_up(self) -> None:
        for name in list(self.down):
            try:
                self.cluster.heal(name)
            except Exception:
                pass
            try:
                self.cluster.restart(name)
            except Exception as e:
                self.log(f"could not restart {name}: {e}")
            self.down.discard(name)
        # Peers must be idle before the next scenario starts
        deadline = time.time() + 300
        while time.time() < deadline:
            busy = [n for n in self.cluster.names
                    if any(j.get("status") == "running" for j in (self.cluster.worker_jobs(n) or []))]
            if not busy:
                return
            time.sleep(3)

    def cancel_leftovers(self, rids: list[str]) -> None:
        for rid in rids:
            if self.sender.state(rid).get("status") not in ("succeeded", "failed", "killed"):
                self.sender.homie("kill", rid, cwd=self.proj, timeout=60)


# ----------------------------------------------------------------------
# Scenarios
# ----------------------------------------------------------------------

def s_cold_start(ctx: Ctx, r: Result) -> None:
    """One run per worker at once, on fresh machines: builds the environment everywhere."""
    n = len(ctx.cluster.names)
    steps = 60 if ctx.p.name == "local" else 300
    rids = ctx.map([f"--tag cold{i} --seed {i}" for i in range(n)], steps)
    r.runs = rids
    for rid in rids:
        ctx.wait(rid, 2400)
    peers = set()
    for i, rid in enumerate(rids):
        st = ctx.sender.state(rid)
        r.check(f"run {i} succeeded", st.get("status") == "succeeded", st.get("error") or "")
        peers |= {a["peer"] for a in st.get("attempts", [])}
        r.metrics[f"run{i}"] = ctx.timing(rid)
    r.check("every worker took a run", len(peers) == n, f"peers used: {sorted(peers)}")
    # Fresh machines build the environment; a reused machine (e.g. local Docker) may have it cached
    r.metrics["environment_built"] = any(ctx.events(rid, "build") for rid in rids)
    sps = [m["steps_per_s"] for i in range(n) if (m := ctx.metrics_file(f"cold{i}"))]
    if sps:
        ctx.p.sps = statistics.median(sps)
        r.metrics["steps_per_s"] = {f"run{i}": round(v, 1) for i, v in enumerate(sps)}
        gpus = {m.get("gpu") for i in range(n) if (m := ctx.metrics_file(f"cold{i}"))}
        r.metrics["devices"] = sorted(str(g) for g in gpus)
    r.metrics["calibrated"] = {"steps_per_s": round(ctx.p.sps, 1), "ckpt_every": ctx.p.ckpt_every}


def s_warm_start(ctx: Ctx, r: Result) -> None:
    """Same again: environments and code are cached, so runs should start in seconds."""
    n = len(ctx.cluster.names)
    rids = ctx.map([f"--tag warm{i} --seed {i}" for i in range(n)], ctx.p.steps(ctx.p.short_s / 3))
    r.runs = rids
    starts = []
    for i, rid in enumerate(rids):
        st = ctx.wait(rid, 900)
        t = ctx.timing(rid)
        r.metrics[f"run{i}"] = t
        starts.append(t["to_first_start_s"] or 1e9)
        r.check(f"run {i} succeeded", st.get("status") == "succeeded", st.get("error") or "")
        r.check(f"run {i} didn't rebuild", not ctx.events(rid, "build"))
    limit = 20 if ctx.p.name == "local" else 45
    r.metrics["median_start_s"] = round(statistics.median(starts), 1)
    r.check(f"median time to start under {limit}s", statistics.median(starts) < limit, f"{starts}")


def s_sweep(ctx: Ctx, r: Result) -> None:
    """Twice as many runs as workers: they queue, spread out, and all finish."""
    n = len(ctx.cluster.names)
    lines = [f"--tag sweep{i} --seed {i} --lr {lr}" for i, lr in enumerate([3e-3, 1e-3, 3e-4] * n)][: 2 * n]
    t0 = time.time()
    rids = ctx.map(lines, ctx.p.steps(ctx.p.short_s))
    r.runs = rids
    for rid in rids:
        ctx.wait(rid, 2400)
    makespan = time.time() - t0
    per_peer: dict[str, int] = {}
    busy = 0.0
    for i, rid in enumerate(rids):
        st = ctx.sender.state(rid)
        r.check(f"run {i} succeeded", st.get("status") == "succeeded", st.get("error") or "")
        for a in st.get("attempts", []):
            per_peer[a["peer"]] = per_peer.get(a["peer"], 0) + 1
            busy += (a.get("end") or time.time()) - a["start"]
    r.metrics.update({
        "runs": len(rids), "makespan_s": round(makespan, 1), "runs_per_peer": per_peer,
        "utilization": round(busy / (n * makespan), 2),
        "losses": {f"lr={l.split('--lr ')[1]}": round(m["final_loss"], 4)
                   for i, l in enumerate(lines) if (m := ctx.metrics_file(f"sweep{i}"))},
    })
    r.check("work spread over every worker", len(per_peer) == n, str(per_peer))
    r.check("utilization above 50%", busy / (n * makespan) > 0.5, f"{busy / (n * makespan):.2f}")


def s_data_cache(ctx: Ctx, r: Result) -> None:
    """A dataset goes to a peer once; the second run on that peer sends only code."""
    import sys
    sys.path.insert(0, str(WORKLOAD))
    from make_data import make  # noqa
    data_dir = ctx.cluster.root / "dataset"
    if not (data_dir / "data.npz").exists():
        make(str(data_dir), ctx.p.data_mb)
    size_mb = (data_dir / "data.npz").stat().st_size / 1e6
    peer = ctx.cluster.names[0]
    steps = ctx.p.steps(ctx.p.short_s / 3)
    a = ctx.run("data1", steps, opts=("--data", str(data_dir), "--peer", peer))
    ctx.wait(a, 1800)
    b = ctx.run("data2", steps, opts=("--data", str(data_dir), "--peer", peer))
    ctx.wait(b, 1800)
    r.runs = [a, b]
    ta, tb = ctx.timing(a), ctx.timing(b)
    r.metrics.update({"dataset_mb": round(size_mb, 1), "first": ta, "second": tb})
    for rid in (a, b):
        st = ctx.sender.state(rid)
        r.check(f"{rid} succeeded", st.get("status") == "succeeded", st.get("error") or "")
    r.check("job read the dataset", "data.npz" in ctx.sender.output(a), ctx.sender.output(a)[:300])
    r.check("first run uploaded the dataset", ta["upload_mb"] >= size_mb * 0.9, f"{ta['upload_mb']} MB")
    r.check("second run didn't", tb["upload_mb"] < 1.0, f"{tb['upload_mb']} MB")


def _interrupt(ctx: Ctx, r: Result, how: str) -> None:
    steps = ctx.p.steps(ctx.p.long_s)
    rid = ctx.run(f"{how}1", steps, "--seed", "42")
    r.runs = [rid]
    victim = ctx.wait_progress(rid, int(steps * 0.3), 1800)
    at_step = ctx.steps_seen(rid)[-1]
    synced_before = len(ctx.events(rid, "ckpt"))
    t_cut = time.time()
    ctx.log(f"  {how}: {victim} at step {at_step}/{steps}")
    ctx.down.add(victim)
    if how == "preempt":
        threading.Thread(target=ctx.cluster.preempt, args=(victim,), daemon=True).start()
    elif how == "crash":
        ctx.cluster.crash(victim)
    else:
        ctx.cluster.partition(victim, "blackhole")
        if ctx.cluster.worker_jobs(victim) is not None:
            raise RuntimeError(f"test harness bug: {victim} is still reachable after cutting its link")

    if how == "partition":
        # Keep the link down until the run has moved on, then restore it
        ctx.sender.wait_for(lambda: len(ctx.events(rid, "start")) >= 2, 600, "the run to move on", rid)
        t_heal = time.time()
        ctx.cluster.heal(victim)
        ctx.down.discard(victim)
        old_job = ctx.sender.state(rid)["attempts"][0]
        zombie_id = f"{rid}.1"

        def zombie_gone():
            jobs = ctx.cluster.worker_jobs(victim)
            return jobs is not None and not any(j["job_id"] == zombie_id and j["status"] == "running" for j in jobs)

        try:
            ctx.sender.wait_for(zombie_gone, 180, "the abandoned attempt to be stopped")
            r.metrics["zombie_stopped_after_heal_s"] = round(time.time() - t_heal, 1)
            r.check("abandoned attempt stopped once the link was back", True)
        except TimeoutError as e:
            r.check("abandoned attempt stopped once the link was back", False, str(e)[:300])

    st = ctx.wait(rid, 2400)
    ev = ctx.events(rid)
    starts = [e["t"] for e in ev if e["k"] == "start"]
    resumed = ctx.resumed_from(rid)
    m = ctx.metrics_file(f"{how}1")
    r.check("run succeeded", st.get("status") == "succeeded", st.get("error") or "")
    r.check("moved to another peer", len({a["peer"] for a in st.get("attempts", [])}) >= 2,
            str([(a["peer"], a.get("outcome")) for a in st.get("attempts", [])]))
    expected = {"preempt": "preempted", "crash": "lost", "partition": "lost"}[how]
    r.check(f"first attempt recorded as {expected}", st.get("attempts", [{}])[0].get("outcome") == expected,
            str(st.get("attempts", [{}])[0]))
    r.check("resumed from a checkpoint, not from scratch", bool(resumed), f"resumed_from={resumed}")
    r.check("finished every step", bool(m) and m["steps"] == steps, str(m))
    later = [t for t in starts if t > t_cut]
    r.metrics.update({
        "victim": victim,
        "interrupted_at_step": at_step,
        "resumed_from_step": resumed,
        "steps_redone": max(0, at_step - resumed) if resumed is not None else at_step,
        "recovery_s": round(later[0] - t_cut, 1) if later else None,
        "checkpoints_synced_before_cut": synced_before,
        **{k: v for k, v in ctx.timing(rid).items() if k in ("attempts", "upload_mb", "wall_s")},
    })
    if how == "preempt":
        r.check("no steps lost (SIGTERM checkpoint)", resumed is not None and resumed >= at_step,
                f"cut at {at_step}, resumed {resumed}")
    if how in ("crash", "partition"):
        warn = next((e["t"] for e in ev if e["k"] == "warn" and "unreachable" in e["d"]), None)
        r.metrics["detected_after_s"] = round(warn - t_cut, 1) if warn else None


def s_preempt(ctx: Ctx, r: Result) -> None:
    """The owner stops their machine mid-training (Ctrl+C / SIGTERM): checkpoint, move, continue."""
    _interrupt(ctx, r, "preempt")


def s_crash(ctx: Ctx, r: Result) -> None:
    """A machine dies without warning (power cut): detect it, continue from the last checkpoint."""
    _interrupt(ctx, r, "crash")


def s_partition(ctx: Ctx, r: Result) -> None:
    """The link to a machine goes dead while it keeps training: move on, then stop the stray copy."""
    _interrupt(ctx, r, "partition")


def s_churn(ctx: Ctx, r: Result) -> None:
    """Several runs while machines keep dropping out and coming back."""
    n = len(ctx.cluster.names)
    steps = ctx.p.steps(ctx.p.long_s * 0.6)
    rids = ctx.map([f"--tag churn{i} --seed {i}" for i in range(n + 1)], steps)
    r.runs = rids
    rng = random.Random(7)
    events = []
    stop = threading.Event()

    def chaos():
        time.sleep(ctx.p.long_s * 0.25)
        while not stop.is_set():
            running = {ctx.current_peer(rid) for rid in rids} - {None} - ctx.down
            if running and len(ctx.down) == 0:
                victim = rng.choice(sorted(running))
                how = rng.choice(["preempt", "crash"])
                ctx.log(f"  churn: {how} {victim}")
                events.append((round(time.time()), how, victim))
                ctx.down.add(victim)
                try:
                    getattr(ctx.cluster, how)(victim)
                    if stop.wait(ctx.p.long_s * 0.3):
                        break
                    ctx.cluster.restart(victim)
                except Exception as e:
                    ctx.log(f"  churn: {e}")
                ctx.down.discard(victim)
            if stop.wait(ctx.p.long_s * 0.25):
                break

    t = threading.Thread(target=chaos, daemon=True)
    t.start()
    try:
        for rid in rids:
            ctx.wait(rid, 3600)
    finally:
        stop.set()
        t.join(timeout=600)
    attempts = 0
    for i, rid in enumerate(rids):
        st = ctx.sender.state(rid)
        attempts += len(st.get("attempts", []))
        m = ctx.metrics_file(f"churn{i}")
        r.check(f"run {i} finished all steps", st.get("status") == "succeeded" and bool(m) and m["steps"] == steps,
                st.get("error") or "")
    r.metrics.update({"runs": len(rids), "disruptions": len(events), "attempts": attempts,
                      "extra_attempts": attempts - len(rids), "chaos": events})
    r.check("at least one disruption happened", len(events) >= 1)


def s_infeasible(ctx: Ctx, r: Result) -> None:
    """Asking for hardware nobody has fails clearly instead of hanging."""
    opts = ("--gpu-mem", "100000", "--queue-timeout", "20") if ctx.cluster.gpu else ("--gpu", "--queue-timeout", "20")
    rid = ctx.run("nope", 10, opts=opts)
    r.runs = [rid]
    st = ctx.wait(rid, 120)
    r.check("failed", st.get("status") == "failed")
    r.check("says why", "No suitable peer" in (st.get("error") or ""), st.get("error") or "")


def s_script_failure(ctx: Ctx, r: Result) -> None:
    """A crashing script fails once and reports its exit code; it isn't retried endlessly."""
    rid = ctx.run("boom", 200, "--fail-at", "7")
    r.runs = [rid]
    st = ctx.wait(rid, 600)
    r.check("failed with the script's exit code", st.get("status") == "failed" and st.get("exit_code") == 3, str(st.get("exit_code")))
    r.check("only one attempt", len(st.get("attempts", [])) == 1, str(st.get("attempts")))


SCENARIOS = [
    ("cold_start", "Cold start on every worker", s_cold_start),
    ("warm_start", "Warm start (cached environment)", s_warm_start),
    ("sweep", "Hyperparameter sweep (2 runs per worker)", s_sweep),
    ("data_cache", "Dataset sent once per peer", s_data_cache),
    ("preempt", "Graceful preemption mid-training", s_preempt),
    ("crash", "Hard crash mid-training", s_crash),
    ("partition", "Network partition + stray attempt cleanup", s_partition),
    ("churn", "Runs under machine churn", s_churn),
    ("infeasible", "Impossible hardware request", s_infeasible),
    ("script_failure", "Script that crashes", s_script_failure),
]


def run_all(ctx: Ctx, only: Optional[list[str]] = None, on_result: Callable[[Result], None] = lambda r: None) -> list[Result]:
    results = []
    for key, title, fn in SCENARIOS:
        if only and key not in only and key != "cold_start":
            continue  # cold_start always runs: it calibrates the run lengths
        ctx.log(f"▶ {title}")
        r = Result(key, title)
        t0 = time.time()
        try:
            fn(ctx, r)
        except KeyboardInterrupt:
            r.error = "interrupted (budget or Ctrl+C)"
            r.seconds = time.time() - t0
            results.append(r)
            on_result(r)
            raise
        except Exception as e:
            r.error = f"{type(e).__name__}: {e}"[:4000]
            ctx.log(traceback.format_exc()[-1500:])
        finally:
            ctx.cancel_leftovers(r.runs)
            ctx.ensure_all_up()
        r.seconds = time.time() - t0
        results.append(r)
        on_result(r)
        ctx.log(f"{'✓' if r.ok else '✗'} {title} ({r.seconds:.0f}s)"
                + ("" if r.ok else f": {r.error or [c[0] for c in r.checks if not c[1]]}"))
    return results
