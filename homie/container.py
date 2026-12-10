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

from .jobs import Job, JobResult, safe_relpath


JOB_LABEL = "homie.job_id"
DEFAULT_WORKDIR = "/workspace"


@dataclass
class OutputChunk:
    """A chunk of output from a running container."""
    stream: str  # "stdout" or "stderr"
    data: str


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


class ContainerExecutor:
    """Execute jobs inside Docker containers with security constraints."""

    def __init__(self, config: Optional[ContainerConfig] = None):
        self.config = config or ContainerConfig()
        self._client: Optional[docker.DockerClient] = None
        self._running_containers: dict[str, docker.models.containers.Container] = {}
        self._container_lock = threading.Lock()

    @property
    def client(self) -> docker.DockerClient:
        """Lazy-load Docker client."""
        if self._client is None:
            self._client = docker.from_env()
        return self._client

    def is_available(self) -> bool:
        """Check if Docker is available."""
        try:
            self.client.ping()
            return True
        except Exception:
            return False

    def has_gpu_support(self) -> bool:
        """Check if GPU passthrough is available."""
        try:
            self.client.containers.run(
                "nvidia/cuda:12.1-base-ubuntu22.04",
                "nvidia-smi",
                device_requests=[DeviceRequest(count=-1, capabilities=[["gpu"]])],
                remove=True,
            )
            return True
        except Exception:
            return False

    def _get_command(self, job: Job) -> list:
        """Detect how to run the script based on extension."""
        ext = Path(job.filename).suffix.lower()

        commands = {
            ".py": ["python", job.filename],
            ".js": ["node", job.filename],
            ".sh": ["bash", job.filename],
            ".rb": ["ruby", job.filename],
            ".pl": ["perl", job.filename],
            ".php": ["php", job.filename],
        }

        base_cmd = commands.get(ext, ["python", job.filename])
        return base_cmd + job.args

    def _ensure_image(self, image: str) -> None:
        """Pull image if not available locally."""
        try:
            self.client.images.get(image)
        except docker.errors.ImageNotFound:
            print(f"Pulling image {image}...")
            self.client.images.pull(image)

    def _image_workdir(self, image: str) -> str:
        """The image's WORKDIR, which is where the job folder is mounted."""
        workdir = self.client.images.get(image).attrs.get("Config", {}).get("WorkingDir") or ""
        if not workdir or workdir == "/":
            return DEFAULT_WORKDIR
        return workdir

    def _seed_from_image(self, image: str, workdir: str, workspace: str) -> None:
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

    def execute_streaming(
        self,
        job: Job,
        on_output: Callable[[OutputChunk], None],
    ) -> JobResult:
        """Execute a job inside a container, streaming output via callback.

        Output is streamed until the container exits, so nothing printed at
        the end is lost. The job is killed if it runs past the configured
        timeout.
        """
        # Outer folder stays private (0700); the inner job folder is opened up
        # so the container's non-root user can write to it on Linux hosts.
        outer = tempfile.mkdtemp(prefix=f"homie_{job.job_id}_")
        workspace = os.path.join(outer, "job")
        os.mkdir(workspace)
        container = None
        start_time = time.time()

        try:
            image = job.image
            self._ensure_image(image)
            workdir = self._image_workdir(image)

            self._seed_from_image(image, workdir, workspace)
            self._prepare_workspace(workspace, job)
            _open_permissions(workspace)
            before = _snapshot(workspace)

            run_kwargs = {
                "image": image,
                "command": self._get_command(job),
                "detach": True,
                "working_dir": workdir,
                "volumes": {workspace: {"bind": workdir, "mode": "rw"}},
                "labels": {JOB_LABEL: job.job_id},
                # Resource limits
                "nano_cpus": int(self.config.cpu_limit * 1e9),
                "mem_limit": self.config.memory_limit,
                "pids_limit": self.config.pids_limit,
                # Security constraints
                "network_mode": self.config.network_mode,
                "read_only": True,
                "user": "1000:1000",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                # Writable scratch space (not sent back)
                "tmpfs": {"/tmp": f"size={self.config.tmp_size},mode=1777"},
                "environment": {
                    "HOMIE_JOB_ID": job.job_id,
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    # The container user has no home folder and the root
                    # filesystem is read-only; caches (pip, torch, HF,
                    # matplotlib) go to /tmp instead.
                    "HOME": "/tmp",
                    "XDG_CACHE_HOME": "/tmp/.cache",
                    "MPLCONFIGDIR": "/tmp/.matplotlib",
                },
            }

            if job.require_gpu:
                run_kwargs["device_requests"] = [
                    DeviceRequest(count=-1, capabilities=[["gpu"]])
                ]

            container = self.client.containers.run(**run_kwargs)

            with self._container_lock:
                self._running_containers[job.job_id] = container

            # One reader per stream. logs(follow=True) ends only when the
            # container exits, and has no read timeout, so long silent stretches
            # (e.g. a slow epoch) don't end the stream.
            stdout_full: list[str] = []
            stderr_full: list[str] = []
            readers = [
                threading.Thread(
                    target=self._pump_logs,
                    args=(container.id, name, sink, on_output),
                    daemon=True,
                )
                for name, sink in (("stdout", stdout_full), ("stderr", stderr_full))
            ]
            for r in readers:
                r.start()

            timed_out = False
            timeout = self.config.timeout if self.config.timeout and self.config.timeout > 0 else None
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

            output_files = self._collect_outputs(workspace, before)
            runtime = time.time() - start_time

            error = None
            if timed_out:
                error = f"Execution timed out after {self.config.timeout}s (limit set by the peer)"
            elif exit_code == 137:
                error = "Container was killed (out of memory, or stopped with homie kill)"

            return JobResult(
                job_id=job.job_id,
                exit_code=exit_code,
                stdout="".join(stdout_full),
                stderr="".join(stderr_full),
                output_files=output_files,
                runtime_seconds=runtime,
                error=error,
            )

        except docker.errors.ImageNotFound as e:
            return JobResult(
                job_id=job.job_id,
                exit_code=-1,
                stdout="",
                stderr="",
                runtime_seconds=0,
                error=f"Docker image not found: {e}",
            )
        except Exception as e:
            return JobResult(
                job_id=job.job_id,
                exit_code=-1,
                stdout="",
                stderr="",
                runtime_seconds=time.time() - start_time,
                error=str(e),
            )
        finally:
            with self._container_lock:
                self._running_containers.pop(job.job_id, None)

            if container:
                try:
                    container.remove(force=True)
                except Exception:
                    pass
            shutil.rmtree(outer, ignore_errors=True)

    def _pump_logs(
        self,
        container_id: str,
        stream: str,
        sink: list[str],
        on_output: Callable[[OutputChunk], None],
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
                    sink.append(text)
                    on_output(OutputChunk(stream=stream, data=text))
            tail = decoder.decode(b"", final=True)
            if tail:
                sink.append(tail)
                on_output(OutputChunk(stream=stream, data=tail))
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
            if container is None:
                matches = self.client.containers.list(filters={"label": f"{JOB_LABEL}={job_id}"})
                if not matches:
                    return False
                container = matches[0]
            container.kill()
            return True
        except Exception:
            return False

    def get_running_job_ids(self) -> list[str]:
        """Get list of currently running job IDs."""
        with self._container_lock:
            return list(self._running_containers.keys())

    def _prepare_workspace(self, workspace: str, job: Job) -> None:
        """Write job files to the workspace, keeping their folder layout."""
        entries = [(job.filename, job.code)] + list(job.files.items())
        for name, content in entries:
            rel = safe_relpath(name)
            file_path = os.path.join(workspace, rel)
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            with open(file_path, "wb") as f:
                f.write(content)

    def _collect_outputs(self, workspace: str, before: Snapshot) -> dict[str, bytes]:
        """Collect files the job created or changed."""
        outputs = {}
        for rel, stat in _snapshot(workspace).items():
            if before.get(rel) == stat:
                continue
            try:
                with open(os.path.join(workspace, rel), "rb") as f:
                    outputs[rel] = f.read()
            except Exception:
                pass
        return outputs


def _snapshot(root: str) -> Snapshot:
    """Size and mtime of every file under root."""
    snap: Snapshot = {}
    for dirpath, _, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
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
