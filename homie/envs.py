"""Dependency environments, built once per peer and reused.

A run's pip requirements plus its base image hash to an env id. Workers
build `homie-env:<id>` (Docker) or a venv (native runs) the first time they
see that id and keep it, so later runs start immediately. Builds are the only
step with internet access; the job itself still runs offline.
"""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from typing import Callable, Optional

from .config import homie_dir

ENV_LABEL = "homie.env"
IMAGE_REPO = "homie-env"

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class BuildError(Exception):
    pass


def env_id(runtime: str, base_image: str, requirements: Optional[str]) -> str:
    """Stable id for (runtime, base image, requirements)."""
    norm = "\n".join(sorted(l.strip() for l in (requirements or "").splitlines() if l.strip()))
    key = f"{runtime}\n{base_image if runtime == 'docker' else ''}\n{norm}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _tail(lines: list[str], n: int = 15) -> str:
    return "\n".join(l.rstrip() for l in lines[-n:])


# ----------------------------------------------------------------------
# Docker
# ----------------------------------------------------------------------

def docker_image_tag(eid: str) -> str:
    return f"{IMAGE_REPO}:{eid}"


def ensure_docker_env(
    client, base_image: str, requirements: Optional[str], eid: str, log: Callable[[str], None]
) -> str:
    """Image to run the job in: the base image, or a cached build with the requirements."""
    if not requirements:
        return base_image
    tag = docker_image_tag(eid)
    with _lock(f"docker:{eid}"):
        try:
            client.images.get(tag)
            return tag
        except Exception:
            pass

        log(f"Building environment {eid} (first run on this peer; cached afterwards)")
        dockerfile = (
            f"FROM {base_image}\n"
            "ENV PIP_ROOT_USER_ACTION=ignore PIP_DISABLE_PIP_VERSION_CHECK=1\n"
            "COPY requirements.txt /tmp/homie-requirements.txt\n"
            "RUN python -m pip install --no-cache-dir -r /tmp/homie-requirements.txt\n"
            f"LABEL {ENV_LABEL}={eid}\n"
        )
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, text in (("Dockerfile", dockerfile), ("requirements.txt", requirements)):
                data = text.encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        buf.seek(0)

        lines: list[str] = []
        error = None
        for chunk in client.api.build(
            fileobj=buf, custom_context=True, tag=tag, rm=True, forcerm=True, decode=True, pull=False
        ):
            if "stream" in chunk:
                for line in chunk["stream"].splitlines():
                    if line.strip():
                        lines.append(line)
                        log(line)
            if "error" in chunk:
                error = chunk["error"]
        if error:
            raise BuildError(f"Installing requirements failed:\n{_tail(lines)}\n{error}".strip())
        log(f"Environment {eid} ready")
        return tag


def cached_docker_envs(client) -> list[str]:
    try:
        images = client.images.list(filters={"label": ENV_LABEL})
    except Exception:
        return []
    ids = []
    for img in images:
        eid = (img.labels or {}).get(ENV_LABEL)
        if eid:
            ids.append(eid)
    return sorted(set(ids))


# ----------------------------------------------------------------------
# Native (venv)
# ----------------------------------------------------------------------

def venvs_dir() -> Path:
    return homie_dir() / "cache" / "venvs"


_PY_TAG = f"py{sys.version_info[0]}{sys.version_info[1]}"


def _venv_dir(eid: str) -> Path:
    # Keyed by this peer's Python too: a venv is tied to the interpreter that made it
    return venvs_dir() / f"{eid}-{_PY_TAG}"


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_native_env(requirements: Optional[str], eid: str, log: Callable[[str], None]) -> Path:
    """Python interpreter of a cached venv with the requirements installed."""
    venv = _venv_dir(eid)
    with _lock(f"native:{eid}"):
        if (venv / ".homie-ready").exists():
            return _venv_python(venv)
        shutil.rmtree(venv, ignore_errors=True)
        venv.parent.mkdir(parents=True, exist_ok=True)
        log(f"Building environment {eid} (first run on this peer; cached afterwards)")
        uv = shutil.which("uv")
        lines: list[str] = []

        def run(cmd: list[str]) -> None:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in proc.stdout:
                if line.strip():
                    lines.append(line)
                    log(line.rstrip())
            if proc.wait() != 0:
                raise BuildError(f"Installing requirements failed:\n{_tail(lines)}")

        try:
            if uv:
                run([uv, "venv", "--quiet", "--python", sys.executable, str(venv)])
            else:
                run([sys.executable, "-m", "venv", str(venv)])
            py = _venv_python(venv)
            if requirements:
                req = venv / "homie-requirements.txt"
                req.write_text(requirements)
                if uv:
                    run([uv, "pip", "install", "--python", str(py), "-r", str(req)])
                else:
                    run([str(py), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(req)])
        except BuildError:
            shutil.rmtree(venv, ignore_errors=True)
            raise
        except OSError as e:
            shutil.rmtree(venv, ignore_errors=True)
            raise BuildError(f"Could not create a virtual environment: {e}")
        (venv / ".homie-ready").touch()
        log(f"Environment {eid} ready")
        return _venv_python(venv)


def cached_native_envs() -> list[str]:
    d = venvs_dir()
    if not d.exists():
        return []
    suffix = f"-{_PY_TAG}"
    return sorted(
        p.name[: -len(suffix)] for p in d.iterdir()
        if p.name.endswith(suffix) and (p / ".homie-ready").exists()
    )
