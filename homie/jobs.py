"""Job serialization and authentication."""

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class Job:
    """A compute job to be executed on a peer."""

    job_id: str
    sender: str
    filename: str
    code: bytes
    image: str = "python:3.11-slim"  # Docker image to run the job in
    args: list[str] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    require_gpu: bool = False
    timestamp: float = field(default_factory=time.time)


@dataclass
class JobResult:
    """Result of job execution."""

    job_id: str
    exit_code: int
    stdout: str
    stderr: str
    output_files: dict[str, bytes] = field(default_factory=dict)
    runtime_seconds: float = 0.0
    error: Optional[str] = None


def generate_job_id() -> str:
    """Generate a unique job ID."""
    return uuid.uuid4().hex[:8]


MAX_PAYLOAD_BYTES = 100 * 1024 * 1024  # largest job message a worker accepts

# Folders skipped when a whole directory is sent with -f
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache"}


def safe_relpath(name: str) -> str:
    """Return name as a normalized relative path, or raise ValueError.

    Job file names come from the network, so they must never point outside the
    job's folder (no absolute paths, no '..').
    """
    if not name or "\\" in name:
        raise ValueError(f"Invalid file path in job: {name!r}")
    norm = os.path.normpath(name)
    if os.path.isabs(norm) or norm == "." or norm.split(os.sep)[0] == "..":
        raise ValueError(f"Invalid file path in job: {name!r}")
    return norm


def _job_path(fp: Path, base: Path) -> str:
    """Path a file should have inside the job folder.

    Files under the script's folder keep their layout relative to it
    (proj/src/model.py -> src/model.py when running proj/train.py); anything
    else lands at the top level under its own name.
    """
    try:
        return fp.resolve().relative_to(base).as_posix()
    except ValueError:
        return fp.name


def collect_files(paths: list[str], base: Path) -> dict[str, bytes]:
    """Read files and folders given with -f, keeping their relative layout."""
    files: dict[str, bytes] = {}
    for raw in paths:
        fp = Path(raw)
        if not fp.exists():
            raise FileNotFoundError(f"File not found: {raw}")
        if fp.is_dir():
            root = fp.resolve()
            try:
                prefix = root.relative_to(base).as_posix()
            except ValueError:
                prefix = root.name
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for name in filenames:
                    full = Path(dirpath) / name
                    rel = full.relative_to(root).as_posix()
                    key = rel if prefix in ("", ".") else f"{prefix}/{rel}"
                    files[key] = full.read_bytes()
        else:
            files[_job_path(fp, base)] = fp.read_bytes()
    return files


def create_job(
    sender: str,
    script_path: str,
    args: list[str] = None,
    extra_files: list[str] = None,
    require_gpu: bool = False,
    image: str = "python:3.11-slim",
) -> Job:
    """Create a job from a script file.

    extra_files may name files or folders; their paths relative to the
    script's folder are preserved so imports like `from src.model import X`
    keep working on the peer.
    """
    path = Path(script_path)
    if not path.exists():
        raise FileNotFoundError(f"Script not found: {script_path}")

    code = path.read_bytes()
    base = path.resolve().parent
    files = collect_files(list(extra_files or []), base)
    files.pop(path.name, None)  # the script itself is sent separately

    return Job(
        job_id=generate_job_id(),
        sender=sender,
        filename=path.name,
        code=code,
        image=image,
        args=args or [],
        files=files,
        require_gpu=require_gpu,
    )


def compute_auth_hmac(job_id: str, timestamp: float, group_secret: str) -> str:
    """Compute HMAC for job authentication."""
    msg = f"{job_id}:{timestamp}".encode()
    return hmac.new(group_secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_auth_hmac(
    job_id: str, timestamp: float, provided_hmac: str, group_secret: str
) -> bool:
    """Verify job authentication HMAC."""
    expected = compute_auth_hmac(job_id, timestamp, group_secret)
    return hmac.compare_digest(expected, provided_hmac)


def serialize_job(job: Job, group_secret: str) -> str:
    """Serialize a job to JSON with authentication."""
    auth_hmac = compute_auth_hmac(job.job_id, job.timestamp, group_secret)

    payload = {
        "job": {
            "job_id": job.job_id,
            "sender": job.sender,
            "filename": job.filename,
            "code": base64.b64encode(job.code).decode(),
            "image": job.image,
            "args": job.args,
            "files": {k: base64.b64encode(v).decode() for k, v in job.files.items()},
            "require_gpu": job.require_gpu,
            "timestamp": job.timestamp,
        },
        "auth": {
            "hmac": auth_hmac,
        },
    }
    return json.dumps(payload)


def deserialize_job(data: str, group_secret: str) -> Job:
    """Deserialize a job from JSON and verify authentication."""
    payload = json.loads(data)

    job_data = payload["job"]
    auth_data = payload["auth"]

    # Verify authentication
    if not verify_auth_hmac(
        job_data["job_id"],
        job_data["timestamp"],
        auth_data["hmac"],
        group_secret,
    ):
        raise ValueError("Job authentication failed - invalid HMAC")

    # Check timestamp freshness (within 5 minutes)
    if abs(time.time() - job_data["timestamp"]) > 300:
        raise ValueError("Job authentication failed - timestamp too old")

    filename = safe_relpath(job_data["filename"])
    for name in job_data["files"]:
        safe_relpath(name)

    return Job(
        job_id=job_data["job_id"],
        sender=job_data["sender"],
        filename=filename,
        code=base64.b64decode(job_data["code"]),
        image=job_data.get("image", "python:3.11-slim"),
        args=job_data["args"],
        files={k: base64.b64decode(v) for k, v in job_data["files"].items()},
        require_gpu=job_data.get("require_gpu", False),
        timestamp=job_data["timestamp"],
    )


def serialize_result(result: JobResult) -> str:
    """Serialize a job result to JSON."""
    return json.dumps(
        {
            "job_id": result.job_id,
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "output_files": {
                k: base64.b64encode(v).decode() for k, v in result.output_files.items()
            },
            "runtime_seconds": result.runtime_seconds,
            "error": result.error,
        }
    )


def deserialize_result(data: str) -> JobResult:
    """Deserialize a job result from JSON."""
    payload = json.loads(data)
    return JobResult(
        job_id=payload["job_id"],
        exit_code=payload["exit_code"],
        stdout=payload["stdout"],
        stderr=payload["stderr"],
        output_files={
            k: base64.b64decode(v) for k, v in payload.get("output_files", {}).items()
        },
        runtime_seconds=payload.get("runtime_seconds", 0.0),
        error=payload.get("error"),
    )
