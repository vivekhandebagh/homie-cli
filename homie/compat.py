"""Differences between macOS, Linux and Windows, in one place."""

import getpass
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path
from typing import Optional

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# Names Windows treats as devices in any folder, with any extension ("nul.txt")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


def safe_console_output() -> None:
    """Show unprintable characters as '?' instead of crashing.

    When output goes to a pipe or file on Windows, Python encodes it as
    cp1252, which has no emoji or box-drawing characters; printing one
    raised UnicodeEncodeError and killed the command.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            # "strict" and "surrogateescape" both raise on an emoji
            if stream is not None and stream.errors not in ("replace", "backslashreplace", "ignore"):
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def default_username() -> str:
    """Login name on any OS ($USER isn't set on Windows)."""
    try:
        name = getpass.getuser()
    except Exception:
        name = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    return name or "homie"


def windows_unsafe_part(part: str) -> bool:
    """True if a path component can't be written safely on Windows.

    Covers drive letters and alternate data streams (':'), device names
    (CON, NUL, COM1...), and trailing dots/spaces, which Windows silently
    strips (so "a." would overwrite "a").
    """
    if ":" in part or part != part.rstrip(" ."):
        return True
    return part.split(".", 1)[0].lower() in _WINDOWS_RESERVED


# ----------------------------------------------------------------------
# Deleting files that may be read-only
# ----------------------------------------------------------------------

def _make_writable_and_retry(func, path, _exc) -> None:
    # Windows refuses to delete read-only files (blobs and dataset links are
    # made read-only on purpose); POSIX only needs the folder to be writable.
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        parent = os.path.dirname(path)
        if parent:
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def rmtree(path) -> None:
    """shutil.rmtree that also removes read-only files, and never raises."""
    if not os.path.lexists(path):
        return
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_make_writable_and_retry)
        else:
            shutil.rmtree(path, onerror=_make_writable_and_retry)
    except OSError:
        pass


def force_unlink(path) -> None:
    """Delete a file even if it's read-only. Raises OSError if that fails."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(path)


# ----------------------------------------------------------------------
# Stopping a process and everything it started
# ----------------------------------------------------------------------

def new_group_kwargs() -> dict:
    """Popen kwargs that put the child in its own process group."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def ask_to_stop(proc: subprocess.Popen) -> None:
    """Polite stop: SIGTERM on POSIX, Ctrl+Break on Windows.

    On Windows a Python job sees this as signal.SIGBREAK, not SIGTERM.
    """
    try:
        if IS_WINDOWS:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError, ValueError):
        try:
            proc.terminate()
        except Exception:
            pass


def kill_tree(proc: subprocess.Popen) -> None:
    """Force-stop a process and its children."""
    try:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
            return
    except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.kill()
    except Exception:
        pass


# ----------------------------------------------------------------------
# Finding Docker
# ----------------------------------------------------------------------

def docker_endpoints() -> list[str]:
    """Docker endpoints to try when the default one doesn't answer.

    The Docker SDK only looks at DOCKER_HOST and the OS default
    (/var/run/docker.sock, or the npipe on Windows). Docker Desktop on newer
    Macs, colima, OrbStack and Rancher Desktop listen elsewhere, and the
    docker CLI finds them through its current context; so do we.
    """
    found: list[str] = []
    docker_cli = shutil.which("docker")
    if docker_cli:
        try:
            out = subprocess.run(
                [docker_cli, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            if out:
                found.append(out)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not IS_WINDOWS:
        home = Path.home()
        for sock in (
            home / ".docker/run/docker.sock",          # Docker Desktop (macOS, Linux)
            home / ".docker/desktop/docker.sock",
            home / ".colima/default/docker.sock",      # colima
            home / ".orbstack/run/docker.sock",        # OrbStack
            home / ".rd/docker.sock",                  # Rancher Desktop
            Path(f"/run/user/{os.getuid()}/docker.sock"),  # rootless Docker
        ):
            if sock.exists():
                found.append(f"unix://{sock}")
    seen = set()
    return [e for e in found if not (e in seen or seen.add(e))]


def docker_tool_dirs() -> list[Path]:
    """Folders where Docker Desktop keeps its helper programs."""
    if IS_WINDOWS:
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("LOCALAPPDATA", "")]
        return [Path(r) / "Docker" / "Docker" / "resources" / "bin" for r in roots if r]
    if IS_MAC:
        return [Path(p) / "Docker.app/Contents/Resources/bin" for p in ("/Applications", str(Path.home() / "Applications"))]
    return [Path("/opt/docker-desktop/bin")]


def missing_credential_helpers() -> list[str]:
    """Credential helpers ~/.docker/config.json asks for that can't be found.

    Docker Desktop sets "credsStore": "desktop"; if its helper isn't on PATH,
    every image build fails before it starts, even for public images.
    """
    import json

    cfg_dir = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
    try:
        with open(Path(cfg_dir) / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return []
    names = set((cfg.get("credHelpers") or {}).values())
    if cfg.get("credsStore"):
        names.add(cfg["credsStore"])
    return sorted(n for n in names if not shutil.which(f"docker-credential-{n}"))


def ensure_docker_tools_on_path() -> None:
    """Put Docker Desktop's helper folder on PATH if a credential helper is missing."""
    if not missing_credential_helpers():
        return
    for d in docker_tool_dirs():
        if d.is_dir() and str(d) not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(d)


def connect_docker():
    """A working docker.DockerClient, trying the usual places Docker listens.

    Raises the first connection error if Docker can't be reached anywhere.
    """
    import docker

    ensure_docker_tools_on_path()
    try:
        client = docker.from_env()
        client.ping()
        client.homie_endpoint = os.environ.get("DOCKER_HOST") or "default"
        return client
    except Exception as e:
        first_error = e
    if os.environ.get("DOCKER_HOST"):
        raise first_error  # the user chose an endpoint; don't second-guess it
    for endpoint in docker_endpoints():
        try:
            client = docker.DockerClient(base_url=endpoint)
            client.ping()
            client.homie_endpoint = endpoint
            return client
        except Exception:
            continue
    raise first_error


def docker_endpoint_of(client) -> Optional[str]:
    """Where connect_docker found Docker: "default", DOCKER_HOST, or a fallback socket."""
    return getattr(client, "homie_endpoint", None)
