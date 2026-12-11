"""Docker container execution with security constraints."""

import codecs
import os
import shutil
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import docker
from docker.types import DeviceRequest

from .jobs import safe_relpath


JOB_LABEL = "homie.job_id"
WORKER_LABEL = "homie.worker"
DEFAULT_WORKDIR = "/workspace"
GPU_PROBE_IMAGE = "python:3.11-slim"


@dataclass
class Execution:
    """How a job's process ended."""
    exit_code: int
    timed_out: bool = False
    oom: bool = False


@dataclass
class ContainerConfig:
    """Configuration for container execution."""

    cpu_limit: float = 2.0
    memory_limit: str = "4g"
    timeout: int = 600  # seconds; 0 or less means no limit
    network_mode: str = "none"
    pids_limit: int = 512
    tmp_size: str = "512m"


# Snapshot of a folder: relative path -> (size, mtime_ns)
Snapshot = dict[str, tuple[int, int]]

_INTERPRETERS = {
    ".py": ["python"],
    ".js": ["node"],
    ".sh": ["bash"],
    ".rb": ["ruby"],
    ".pl": ["perl"],
    ".php": ["php"],
}


def command_for(script: str, args: list[str], python: str = "python") -> list[str]:
    """Command that runs a script, picked by its extension (Python if unknown)."""
    interp = _INTERPRETERS.get(Path(script).suffix.lower(), ["python"])
    if interp == ["python"]:
        interp = [python]
    return interp + [script] + list(args)


class ContainerExecutor:
    """Execute jobs inside Docker containers with security constraints."""

    def __init__(self, config: Optional[ContainerConfig] = None, worker_name: str = ""):
        self.config = config or ContainerConfig()
        self.worker_name = worker_name
        self._client: Optional[docker.DockerClient] = None
        self._running_containers: dict[str, docker.models.containers.Container] = {}
        self._container_lock = threading.Lock()

    @property
    def client(self) -> docker.DockerClient:
        """Lazy-load Docker client."""
        if self._client is None:
            from .compat import connect_docker
            self._client = connect_docker()
        return self._client

    def is_available(self) -> bool:
        """Check if Docker is available."""
        try:
            self.client.ping()
            return True
        except Exception:
            return False

    def has_gpu_support(self) -> bool:
        """Check if NVIDIA GPUs can be used inside containers."""
        if not shutil.which("nvidia-smi"):
            return False  # no NVIDIA driver: nothing to pass through
        try:
            # The NVIDIA Container Toolkit mounts nvidia-smi into any container
            # given --gpus, so the usual job image is enough to test it
            self.ensure_image(GPU_PROBE_IMAGE)
            self.client.containers.run(
                GPU_PROBE_IMAGE,
                "nvidia-smi",
                device_requests=[DeviceRequest(count=-1, capabilities=[["gpu"]])],
                remove=True,
            )
            return True
        except Exception:
            return False

    def ensure_image(self, image: str, log: Callable[[str], None] = lambda _: None) -> None:
        """Pull image if not available locally."""
        try:
            self.client.images.get(image)
        except docker.errors.ImageNotFound:
            log(f"Pulling image {image} (first use on this peer)...")
            self.client.images.pull(image)

    def image_workdir(self, image: str) -> str:
        """The image's WORKDIR, which is where the job folder is mounted."""
        workdir = self.client.images.get(image).attrs.get("Config", {}).get("WorkingDir") or ""
        if not workdir or workdir == "/":
            return DEFAULT_WORKDIR
        return workdir

    def seed_from_image(self, image: str, workdir: str, workspace: str) -> None:
        """Copy the image's own WORKDIR contents into the job folder.

        The job folder is mounted over WORKDIR, which would otherwise hide
        anything the image baked in there (code, configs). Only regular files
        and folders are copied, and every path is checked so a crafted image
        can't write outside the job folder.
        """
        container = None
        tar_path = os.path.join(os.path.dirname(workspace), "seed.tar")
        try:
            container = self.client.containers.create(image, command=["true"])
            try:
                stream, _ = container.get_archive(workdir)
            except docker.errors.NotFound:
                return  # Image has no such folder: nothing to seed
            with open(tar_path, "wb") as f:
                for chunk in stream:
                    f.write(chunk)

            with tarfile.open(tar_path) as tar:
                for member in tar:
                    parts = member.name.split("/", 1)
                    if len(parts) < 2 or not parts[1]:
                        continue  # the top folder itself
                    try:
                        rel = safe_relpath(parts[1])
                    except ValueError:
                        continue
                    dest = os.path.join(workspace, rel)
                    if member.isdir():
                        os.makedirs(dest, exist_ok=True)
                    elif member.isfile():
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        src = tar.extractfile(member)
                        with open(dest, "wb") as out:
                            shutil.copyfileobj(src, out)
                        os.utime(dest, (member.mtime, member.mtime))
                    # symlinks, devices etc. are skipped on purpose
        finally:
            if container is not None:
                try:
                    container.remove(force=True)
                except Exception:
                    pass
            if os.path.exists(tar_path):
                os.unlink(tar_path)

    def run(
        self,
        job_id: str,
        image: str,
        command: list[str],
        workspace: str,
        workdir: str,
        cwd: str,
        mounts: list[tuple[str, str, str]],
        environment: dict[str, str],
        gpu: bool,
        network: bool,
        on_output: Callable[[str, str], None],
        timeout: Optional[int],
    ) -> Execution:
        """Run command in a locked-down container until it exits, streaming output.

        The job folder is mounted at workdir (the image's WORKDIR); extra
        mounts are (host path, container path, "ro"|"rw"). Killed after
        `timeout` seconds, or stopped early with stop() / kill_job().
        """
        volumes = {workspace: {"bind": workdir, "mode": "rw"}}
        for host, target, mode in mounts:
            volumes[host] = {"bind": target, "mode": mode}

        run_kwargs = {
            "image": image,
            "command": command,
            "detach": True,
            # tini as PID 1: forwards SIGTERM to the job (PID 1 itself ignores
            # it) so a stopping peer gives the job a real chance to checkpoint
            "init": True,
            "working_dir": cwd,
            "volumes": volumes,
            "labels": {JOB_LABEL: job_id, WORKER_LABEL: self.worker_name},
            # Resource limits
            "nano_cpus": int(self.config.cpu_limit * 1e9),
            "mem_limit": self.config.memory_limit,
            "pids_limit": self.config.pids_limit,
            # Security constraints
            "network_mode": "bridge" if network else self.config.network_mode,
            "read_only": True,
            "user": "1000:1000",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            # Writable scratch space (not sent back)
            "tmpfs": {"/tmp": f"size={self.config.tmp_size},mode=1777"},
            "environment": {
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                # The container user has no home folder and the root
                # filesystem is read-only; caches (pip, torch, HF,
                # matplotlib) go to /tmp instead.
                "HOME": "/tmp",
                "XDG_CACHE_HOME": "/tmp/.cache",
                "MPLCONFIGDIR": "/tmp/.matplotlib",
                **environment,
            },
        }
        if gpu:
            run_kwargs["device_requests"] = [DeviceRequest(count=-1, capabilities=[["gpu"]])]
            run_kwargs["shm_size"] = "2g"  # PyTorch DataLoader workers share memory through /dev/shm

        container = self.client.containers.run(**run_kwargs)
        with self._container_lock:
            self._running_containers[job_id] = container

        try:
            # One reader per stream. logs(follow=True) ends only when the
            # container exits, and has no read timeout, so long silent
            # stretches (e.g. a slow epoch) don't end the stream.
            readers = [
                threading.Thread(
                    target=self._pump_logs, args=(container.id, name, on_output), daemon=True
                )
                for name in ("stdout", "stderr")
            ]
            for r in readers:
                r.start()

            timed_out = False
            try:
                status = container.wait(timeout=timeout)
                exit_code = status.get("StatusCode", -1)
            except Exception:
                # requests raises ReadTimeout/ConnectionError when the limit hits
                timed_out = True
                try:
                    container.kill()
                except Exception:
                    pass
                try:
                    exit_code = container.wait(timeout=30).get("StatusCode", -1)
                except Exception:
                    exit_code = -1

            for r in readers:
                r.join(timeout=10)

            oom = False
            try:
                container.reload()
                oom = bool(container.attrs.get("State", {}).get("OOMKilled"))
            except Exception:
                pass
            return Execution(exit_code=exit_code, timed_out=timed_out, oom=oom)
        finally:
            with self._container_lock:
                self._running_containers.pop(job_id, None)
            try:
                container.remove(force=True)
            except Exception:
                pass

    def stop(self, job_id: str, grace: int) -> bool:
        """SIGTERM the job, then kill it if it's still running after `grace` seconds."""
        with self._container_lock:
            container = self._running_containers.get(job_id)
        if container is None:
            return False
        try:
            container.stop(timeout=grace)
            return True
        except Exception:
            return False

    def cleanup_orphans(self) -> int:
        """Remove containers this worker left behind (e.g. after a crash)."""
        try:
            leftover = self.client.containers.list(
                all=True, filters={"label": f"{WORKER_LABEL}={self.worker_name}"}
            )
        except Exception:
            return 0
        for c in leftover:
            try:
                c.remove(force=True)
            except Exception:
                pass
        return len(leftover)

    def _pump_logs(
        self,
        container_id: str,
        stream: str,
        on_output: Callable[[str, str], None],
    ) -> None:
        """Forward one of a container's output streams until it exits."""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            chunks = self.client.api.logs(
                container_id,
                stdout=stream == "stdout",
                stderr=stream == "stderr",
                stream=True,
                follow=True,
            )
            for chunk in chunks:
                text = decoder.decode(chunk)
                if text:
                    on_output(stream, text)
            tail = decoder.decode(b"", final=True)
            if tail:
                on_output(stream, tail)
        except Exception:
            pass

    def kill_job(self, job_id: str) -> bool:
        """Kill a running job by ID. Returns True if killed, False if not found.

        Works from any process (e.g. `homie kill --local`), not just the
        daemon that started the job, by finding the container by its label.
        """
        with self._container_lock:
            container = self._running_containers.get(job_id)

        try:
            if container is not None:
                container.kill()
                return True
            # A run id matches each of its attempts (<run>.<attempt>)
            matches = [
                c for c in self.client.containers.list(filters={"label": JOB_LABEL})
                if c.labels.get(JOB_LABEL) == job_id or c.labels.get(JOB_LABEL, "").startswith(job_id + ".")
            ]
            for c in matches:
                c.kill()
            return bool(matches)
        except Exception:
            return False

    def get_running_job_ids(self) -> list[str]:
        """Get list of currently running job IDs."""
        with self._container_lock:
            return list(self._running_containers.keys())


def _snapshot(root: str) -> Snapshot:
    """Size and mtime of every regular file under root (symlinks are skipped, never followed)."""
    import stat as _stat
    snap: Snapshot = {}
    for dirpath, _, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not _stat.S_ISREG(st.st_mode):
                continue
            snap[os.path.relpath(full, root).replace(os.sep, "/")] = (st.st_size, st.st_mtime_ns)
    return snap


def _open_permissions(root: str) -> None:
    """Let the container's user (uid 1000) write anywhere in the job folder."""
    os.chmod(root, 0o777)
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            os.chmod(os.path.join(dirpath, d), 0o777)
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), 0o666)
