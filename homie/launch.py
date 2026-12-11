"""Turn `homie run script.py ...` into a run spec and start its supervisor."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .blobs import BlobStore
from .bundle import (
    BIG_PROJECT_BYTES,
    add_file,
    find_project_root,
    human_bytes,
    local_requirement_lines,
    manifest_id,
    read_requirements,
    scan,
)
from .config import HomieConfig, homie_dir
from .envs import env_id
from .jobs import safe_relpath
from .runs import RunSpec, RunState, new_run_id, spawn_supervisor
from .scheduler import Requirements


class LaunchError(Exception):
    pass


@dataclass
class LaunchOptions:
    args: list = field(default_factory=list)
    gpu: bool = False
    gpu_type: str = "cuda"
    gpu_mem: float = 0.0
    data: Optional[str] = None
    network: bool = False
    image: Optional[str] = None
    env_name: Optional[str] = None
    peer: Optional[str] = None
    files: list = field(default_factory=list)
    no_deps: bool = False
    retries: int = 0
    max_attempts: int = 20
    queue_timeout: int = 0
    lost_after: int = 90
    environment: dict = field(default_factory=dict)
    group: Optional[str] = None
    label: str = ""


def prepare(
    config: HomieConfig, script: str, opts: LaunchOptions, say: Callable[[str], None] = lambda _: None
) -> RunSpec:
    """Hash and stash the project (and data), then write the run's spec."""
    script_path = Path(script).resolve()
    if not script_path.is_file():
        raise LaunchError(f"Script not found: {script}")

    # ---- which image -------------------------------------------------
    if opts.image:
        image = opts.image
    elif opts.env_name:
        if opts.env_name not in config.envs:
            raise LaunchError(
                f"Env '{opts.env_name}' not found (have: {', '.join(config.envs) or 'none'}). "
                "Create one with: homie env create <name> <image>"
            )
        image = config.envs[opts.env_name]
    else:
        image = config.envs.get(config.default_env, "python:3.11-slim")

    # ---- project files -------------------------------------------------
    root = find_project_root(script_path)
    data_path = Path(opts.data).resolve() if opts.data else None
    if data_path and not data_path.exists():
        raise LaunchError(f"Data not found: {opts.data}")
    exclude = [data_path] if data_path and data_path.is_dir() else []
    bundle = scan(root, exclude=exclude)

    entry = script_path.relative_to(root).as_posix()
    if entry not in bundle.files:
        add_file(bundle, script_path, entry)  # e.g. the script itself is gitignored
    for raw in opts.files:
        fp = Path(raw).resolve()
        if not fp.exists():
            raise LaunchError(f"File not found: {raw}")
        paths = [p for p in fp.rglob("*") if p.is_file()] if fp.is_dir() else [fp]
        for p in paths:
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                rel = p.relative_to(fp.parent).as_posix()
            add_file(bundle, p, safe_relpath(rel))

    if bundle.total_bytes > BIG_PROJECT_BYTES:
        biggest = sorted(bundle.files.items(), key=lambda kv: -kv[1][1])[:3]
        names = ", ".join(f"{p} ({human_bytes(s)})" for p, (_, s) in biggest)
        say(
            f"[yellow]Project is {human_bytes(bundle.total_bytes)} (largest: {names}). "
            "Large files are sent once per peer, but consider --data or a .homieignore.[/]"
        )

    # Code goes into the local store, so later edits don't affect this run
    store = BlobStore(homie_dir() / "cache" / "blobs")
    for rel, (h, _) in bundle.files.items():
        if not store.has(h):
            store.put_file(bundle.sources[rel], known_hash=h)

    # ---- dependencies --------------------------------------------------
    requirements = None if opts.no_deps else read_requirements(root)
    if requirements:
        bad = local_requirement_lines(requirements)
        if bad:
            say(f"[yellow]Skipping local requirement lines peers can't install: {', '.join(bad)}[/]")
            requirements = "\n".join(l for l in requirements.splitlines() if l.strip() not in bad) + "\n"
            if not requirements.strip():
                requirements = None
    env_ids = {rt: env_id(rt, image, requirements) for rt in ("docker", "native")}

    # ---- data ----------------------------------------------------------
    data_manifest, data_root, data_id = {}, None, None
    if data_path:
        if data_path.is_dir():
            data_bundle = scan(data_path, use_ignore=False)
            data_root = str(data_path)
        else:
            from .bundle import Bundle
            data_bundle = Bundle(root=data_path.parent)
            add_file(data_bundle, data_path, data_path.name)  # just this file, not its folder
            data_root = str(data_path.parent)
        if not data_bundle.files:
            raise LaunchError(f"No files in {opts.data}")
        data_manifest = {p: list(v) for p, v in data_bundle.files.items()}
        data_id = manifest_id(data_bundle.files)

    # ---- working folder: mirror where you'd run it locally -----------------
    try:
        cwd = Path.cwd().resolve().relative_to(root).as_posix()
    except ValueError:
        cwd = script_path.parent.relative_to(root).as_posix()
    if cwd == ".":
        cwd = ""
    if cwd and not any(p == cwd or p.startswith(cwd + "/") for p in bundle.files):
        cwd = script_path.parent.relative_to(root).as_posix()
        cwd = "" if cwd == "." else cwd

    needs = Requirements(
        gpu=opts.gpu,
        gpu_type=opts.gpu_type,
        gpu_mem_gb=opts.gpu_mem,
        network=opts.network,
        needs_build=bool(requirements),
        env_ids=sorted(set(env_ids.values())),
        data_id=data_id,
        peer=opts.peer,
    )
    spec = RunSpec(
        run_id=new_run_id(),
        sender=config.name,
        script=script,
        entry=entry,
        project_root=str(root),
        manifest={p: list(v) for p, v in bundle.files.items()},
        args=list(opts.args),
        cwd=cwd,
        image=image,
        requirements=requirements,
        env_ids=env_ids,
        data_root=data_root,
        data_manifest=data_manifest,
        data_id=data_id,
        needs=needs.to_dict(),
        environment=dict(opts.environment),
        retries=opts.retries,
        max_attempts=opts.max_attempts,
        queue_timeout=opts.queue_timeout,
        lost_after=opts.lost_after,
        output_dir=str(root),
        group=opts.group,
        label=opts.label,
    )
    spec.save()
    RunState(run_id=spec.run_id).save()
    return spec


def start(spec: RunSpec) -> None:
    spawn_supervisor(spec.run_id)


def summary(spec: RunSpec) -> str:
    n = len(spec.manifest)
    size = sum(s for _, s in spec.manifest.values())
    parts = [f"{n} file(s), {human_bytes(size)}"]
    if spec.requirements:
        parts.append(f"{len(spec.requirements.splitlines())} requirement(s)")
    if spec.data_manifest:
        dsize = sum(s for _, s in spec.data_manifest.values())
        parts.append(f"data: {len(spec.data_manifest)} file(s), {human_bytes(dsize)}")
    return " · ".join(parts)
