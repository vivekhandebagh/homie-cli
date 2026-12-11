"""Runs: what you asked for (spec), where it stands (state), and what it printed (events).

A run is your request to run a script; each try on a peer is an attempt
(a Job). Everything about a run lives in ~/.homie/runs/<run_id>/:

  spec.json        what to run and what it needs (written once)
  state.json       status, current peer, synced checkpoints (updated by the supervisor)
  events.jsonl     output and progress, one JSON object per line
  checkpoints/     latest copy of the job's /checkpoints folder
  cancel           present once `homie kill` was asked for
  supervisor.log   the supervisor's own errors, if any
"""

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

from .config import homie_dir

TERMINAL = ("succeeded", "failed", "killed")


def runs_dir() -> Path:
    return homie_dir() / "runs"


def run_dir(run_id: str) -> Path:
    return runs_dir() / run_id


def new_run_id() -> str:
    while True:
        rid = uuid.uuid4().hex[:8]
        if not run_dir(rid).exists():
            return rid


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def _from_dict(cls, data: dict):
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class RunSpec:
    run_id: str
    sender: str
    script: str  # as typed, for display
    entry: str  # relative to project_root
    project_root: str
    manifest: dict  # code: relpath -> [sha256, size], all in the local blob store
    args: list = field(default_factory=list)
    cwd: str = ""  # working folder relative to project_root
    image: str = "python:3.11-slim"
    requirements: Optional[str] = None
    env_ids: dict = field(default_factory=dict)  # runtime -> env id
    data_root: Optional[str] = None
    data_manifest: dict = field(default_factory=dict)  # relpath -> [sha256, size], read from data_root
    data_id: Optional[str] = None
    needs: dict = field(default_factory=dict)  # scheduler.Requirements
    environment: dict = field(default_factory=dict)
    retries: int = 0  # extra attempts if the script itself fails
    max_attempts: int = 20  # attempts across preemptions and lost peers
    queue_timeout: int = 0  # give up if no peer is free this long; 0 = wait forever
    lost_after: int = 90  # seconds unreachable before a peer counts as gone
    output_dir: str = ""
    group: Optional[str] = None  # set for runs started together by `homie map`
    label: str = ""  # e.g. "shard 3/8"
    created: float = field(default_factory=time.time)

    def save(self) -> None:
        d = run_dir(self.run_id)
        d.mkdir(parents=True, exist_ok=True)
        _write_json(d / "spec.json", {f.name: getattr(self, f.name) for f in fields(self)})

    @staticmethod
    def load(run_id: str) -> "RunSpec":
        return _from_dict(RunSpec, json.loads((run_dir(run_id) / "spec.json").read_text()))


@dataclass
class RunState:
    run_id: str
    status: str = "queued"  # queued, uploading, starting, running, succeeded, failed, killed
    attempt: int = 1
    submissions: int = 0
    peer: Optional[str] = None
    peer_ip: Optional[str] = None
    peer_port: Optional[int] = None
    job_id: Optional[str] = None
    job_token: Optional[str] = None  # proves to the peer that we sent the current attempt
    offset: int = 0  # events received from the current attempt
    pid: Optional[int] = None
    pid_started: Optional[float] = None
    started: Optional[float] = None
    finished: Optional[float] = None
    exit_code: Optional[int] = None
    error: Optional[str] = None
    message: str = ""  # what it's waiting for, etc.
    checkpoints: dict = field(default_factory=dict)  # relpath -> [sha256, size]
    outputs: list = field(default_factory=list)
    attempts: list = field(default_factory=list)  # [{attempt, peer, start, end, outcome}]
    zombies: list = field(default_factory=list)  # attempts that may still run on a peer we lost

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def save(self) -> None:
        with self._lock:
            data = {f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith("_")}
            _write_json(run_dir(self.run_id) / "state.json", data)

    @staticmethod
    def load(run_id: str) -> Optional["RunState"]:
        try:
            data = json.loads((run_dir(run_id) / "state.json").read_text())
        except (OSError, ValueError):
            return None
        return _from_dict(RunState, data)

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL


class EventLog:
    """Append-only JSONL of what a run printed and did."""

    def __init__(self, run_id: str):
        self.path = run_dir(run_id) / "events.jsonl"
        self._lock = threading.Lock()

    def append(self, kind: str, data="", **extra) -> None:
        line = json.dumps({"t": time.time(), "k": kind, "d": data, **extra})
        with self._lock:
            with open(self.path, "a") as f:
                f.write(line + "\n")


def read_events(run_id: str, offset: int = 0) -> tuple[list[dict], int]:
    """Complete event lines after byte `offset`, and the offset to continue from."""
    path = run_dir(run_id) / "events.jsonl"
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    events = []
    for line in data[: end + 1].splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    return events, offset + end + 1


def list_runs() -> list[tuple[RunSpec, Optional[RunState]]]:
    d = runs_dir()
    if not d.exists():
        return []
    out = []
    for p in d.iterdir():
        if (p / "spec.json").exists():
            try:
                out.append((RunSpec.load(p.name), RunState.load(p.name)))
            except (OSError, ValueError, TypeError):
                pass
    out.sort(key=lambda sr: sr[0].created, reverse=True)
    return out


def resolve_run(prefix: str) -> Optional[str]:
    """Full run id from a unique prefix (job ids like <run>.<n> work too)."""
    prefix = prefix.split(".", 1)[0]
    d = runs_dir()
    if not d.exists():
        return None
    matches = [p.name for p in d.iterdir() if p.name.startswith(prefix) and (p / "spec.json").exists()]
    return matches[0] if len(matches) == 1 else None


def supervisor_alive(state: Optional[RunState]) -> bool:
    if not state or not state.pid:
        return False
    try:
        import psutil
        proc = psutil.Process(state.pid)
        if state.pid_started and abs(proc.create_time() - state.pid_started) > 2:
            return False  # pid reused by another process
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def request_cancel(run_id: str) -> None:
    (run_dir(run_id) / "cancel").touch()


def cancel_requested(run_id: str) -> bool:
    return (run_dir(run_id) / "cancel").exists()


def spawn_supervisor(run_id: str) -> int:
    """Start the background process that sees the run through."""
    d = run_dir(run_id)
    log = open(d / "supervisor.log", "ab")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # survives the terminal closing
    # Make sure the child imports this same homie, even when it isn't installed
    env = dict(os.environ)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "homie.supervisor", run_id],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        cwd=str(d),
        env=env,
        **kwargs,
    )
    log.close()
    return proc.pid


def live_run_hashes() -> set:
    """Blobs that this machine's unfinished runs still need (kept when the cache is pruned)."""
    keep = set()
    for spec, state in list_runs():
        if state is not None and state.terminal:
            continue
        keep |= {h for h, _ in spec.manifest.values()}
        if state:
            keep |= {h for h, _ in state.checkpoints.values()}
    return keep
