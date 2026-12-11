"""Jobs and results as they travel between peers.

A job names its files by content hash (see blobs.py); the bytes travel
separately and only when the peer doesn't have them yet.
"""

import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from .compat import IS_WINDOWS, windows_unsafe_part

from .protocol import is_hash

RUNTIMES = ("docker", "native")
ENV_KEY = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def safe_relpath(name: str) -> str:
    """Return name as a normalized relative path, or raise ValueError.

    Paths come from the network, so they must never point outside the job's
    folder (no absolute paths, no '..').
    """
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise ValueError(f"Invalid file path in job: {name!r}")
    norm = os.path.normpath(name)
    if os.path.isabs(norm) or norm == "." or norm.split(os.sep)[0] == "..":
        raise ValueError(f"Invalid file path in job: {name!r}")
    if IS_WINDOWS and any(windows_unsafe_part(p) for p in norm.split(os.sep)):
        # "D:x" would land on another drive, "nul" is a device, "a." overwrites "a"
        raise ValueError(f"File path can't be used on Windows: {name!r}")
    return norm.replace(os.sep, "/")


def _check_manifest(m, what: str) -> dict[str, str]:
    if not isinstance(m, dict):
        raise ValueError(f"bad {what} manifest")
    out = {}
    for path, h in m.items():
        if not is_hash(h):
            raise ValueError(f"bad hash for {path!r} in {what} manifest")
        out[safe_relpath(path)] = h
    return out


@dataclass
class Job:
    """One attempt at running a run on a peer."""

    job_id: str
    run_id: str
    sender: str
    entry: str  # script path, relative to the project root
    manifest: dict[str, str]  # project files: relpath -> sha256
    args: list[str] = field(default_factory=list)
    attempt: int = 1
    cwd: str = ""  # working folder, relative to the project root
    image: str = "python:3.11-slim"  # base image (docker runtime)
    runtime: str = "docker"
    requirements: Optional[str] = None  # pip requirements, installed into a cached env
    env_id: str = ""
    data_manifest: dict[str, str] = field(default_factory=dict)
    data_id: Optional[str] = None
    checkpoint_manifest: dict[str, str] = field(default_factory=dict)  # resume state
    require_gpu: bool = False
    network: bool = False
    environment: dict[str, str] = field(default_factory=dict)
    token: str = ""  # secret shared by the sender and this job's worker; needed to follow, fetch or kill it
    timestamp: float = field(default_factory=time.time)

    @property
    def filename(self) -> str:
        return self.entry

    def all_hashes(self) -> set[str]:
        return set(self.manifest.values()) | set(self.data_manifest.values()) | set(self.checkpoint_manifest.values())

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "run_id": self.run_id,
            "sender": self.sender,
            "entry": self.entry,
            "manifest": self.manifest,
            "args": self.args,
            "attempt": self.attempt,
            "cwd": self.cwd,
            "image": self.image,
            "runtime": self.runtime,
            "requirements": self.requirements,
            "env_id": self.env_id,
            "data_manifest": self.data_manifest,
            "data_id": self.data_id,
            "checkpoint_manifest": self.checkpoint_manifest,
            "require_gpu": self.require_gpu,
            "network": self.network,
            "environment": self.environment,
            "token": self.token,
            "timestamp": self.timestamp,
        }

    @staticmethod
    def from_dict(d: dict) -> "Job":
        """Build and validate a job received from the network (raises ValueError)."""
        try:
            job_id = str(d["job_id"])
            run_id = str(d["run_id"])
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", job_id) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
                raise ValueError("bad job id")
            manifest = _check_manifest(d["manifest"], "project")
            entry = safe_relpath(d["entry"])
            if entry not in manifest:
                raise ValueError(f"script {entry} is not in the job's files")
            cwd = d.get("cwd") or ""
            if cwd:
                cwd = safe_relpath(cwd)
            runtime = d.get("runtime", "docker")
            if runtime not in RUNTIMES:
                raise ValueError(f"unknown runtime {runtime!r}")
            args = d.get("args") or []
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError("bad args")
            environment = d.get("environment") or {}
            if not isinstance(environment, dict) or not all(
                ENV_KEY.match(k) and isinstance(v, str) and len(v) < 4096 for k, v in environment.items()
            ):
                raise ValueError("bad environment variables")
            requirements = d.get("requirements")
            if requirements is not None and (not isinstance(requirements, str) or len(requirements) > 256 * 1024):
                raise ValueError("bad requirements")
            env_id = str(d.get("env_id") or "")
            if env_id and not re.fullmatch(r"[0-9a-f]{16}", env_id):
                raise ValueError("bad env id")
            token = str(d.get("token") or "")
            if not re.fullmatch(r"[0-9a-f]{32,64}", token):
                raise ValueError("job has no valid token")
            data_id = d.get("data_id")
            if data_id is not None and not re.fullmatch(r"[0-9a-f]{16}", str(data_id)):
                raise ValueError("bad data id")
            return Job(
                job_id=job_id,
                run_id=run_id,
                sender=str(d["sender"]),
                entry=entry,
                manifest=manifest,
                args=args,
                attempt=int(d.get("attempt", 1)),
                cwd=cwd,
                image=str(d.get("image") or "python:3.11-slim"),
                runtime=runtime,
                requirements=requirements,
                env_id=env_id,
                data_manifest=_check_manifest(d.get("data_manifest") or {}, "data"),
                data_id=data_id,
                checkpoint_manifest=_check_manifest(d.get("checkpoint_manifest") or {}, "checkpoint"),
                require_gpu=bool(d.get("require_gpu", False)),
                network=bool(d.get("network", False)),
                environment=environment,
                token=token,
                timestamp=float(d.get("timestamp", time.time())),
            )
        except (KeyError, TypeError, AttributeError) as e:
            raise ValueError(f"malformed job: {e}")


FileList = dict[str, list]  # relpath -> [sha256, size]


@dataclass
class JobResult:
    """Outcome of one attempt. Files are referenced by hash and fetched separately."""

    job_id: str
    exit_code: int
    runtime_seconds: float = 0.0
    error: Optional[str] = None
    error_code: Optional[str] = None
    outputs: FileList = field(default_factory=dict)  # files the job created or changed
    checkpoints: FileList = field(default_factory=dict)  # final state of /checkpoints

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.error is None

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "exit_code": self.exit_code,
            "runtime_seconds": self.runtime_seconds,
            "error": self.error,
            "error_code": self.error_code,
            "outputs": self.outputs,
            "checkpoints": self.checkpoints,
        }

    @staticmethod
    def from_dict(d: dict) -> "JobResult":
        def files(m) -> FileList:
            out = {}
            for p, v in (m or {}).items():
                h, size = v
                if not is_hash(h):
                    raise ValueError("bad hash in result")
                out[safe_relpath(p)] = [h, int(size)]
            return out

        return JobResult(
            job_id=str(d.get("job_id", "")),
            exit_code=int(d.get("exit_code", -1)),
            runtime_seconds=float(d.get("runtime_seconds") or 0.0),
            error=d.get("error"),
            error_code=d.get("error_code"),
            outputs=files(d.get("outputs")),
            checkpoints=files(d.get("checkpoints")),
        )


def error_result(job_id: str, code: str, message: str) -> JobResult:
    return JobResult(job_id=job_id, exit_code=-1, error=message, error_code=code)
