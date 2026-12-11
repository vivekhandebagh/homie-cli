"""Runs one job on this worker: environment, files, execution, checkpoints, outputs."""

import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .blobs import BlobStore
from .bundle import hashes_id
from .config import HomieConfig, homie_dir
from .container import ContainerExecutor, _open_permissions, _snapshot, command_for
from .envs import BuildError, ensure_docker_env, ensure_native_env, env_id
from .jobs import FileList, Job, JobResult, error_result
from .native import NativeExecutor
from .protocol import ErrorCode

CHECKPOINT_MOUNT = "/checkpoints"
DATA_MOUNT = "/data"

Emit = Callable[[bytes, bytes], None]


def datasets_dir() -> Path:
    return homie_dir() / "cache" / "datasets"


def _ready_marker(root: Path) -> Path:
    # Kept beside the dataset, not in it: the dataset folder is what jobs see
    return root.with_name(f"{root.name}.ready")


def cached_datasets() -> list[str]:
    d = datasets_dir()
    if not d.exists():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir() and _ready_marker(p).exists())


_dataset_lock = threading.Lock()


def ensure_dataset(store: BlobStore, data_id: str, manifest: dict[str, str]) -> Path:
    """Folder holding the dataset, assembled once from hard-linked blobs and reused."""
    if hashes_id(manifest) != data_id:
        raise ValueError("dataset id doesn't match its files")
    root = datasets_dir() / data_id
    with _dataset_lock:
        ready = _ready_marker(root)
        if ready.exists() and root.is_dir():
            os.utime(ready)
            return root
        tmp = root.with_name(f".{data_id}.tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for rel, h in manifest.items():
            store.link_out(h, tmp / rel)
        for dirpath, dirnames, _ in os.walk(tmp):
            for d in dirnames:
                os.chmod(os.path.join(dirpath, d), 0o755)
        os.chmod(tmp, 0o755)
        shutil.rmtree(root, ignore_errors=True)
        os.replace(tmp, root)
        ready.touch()
        return root


def prune_datasets(max_age_days: float = 7.0) -> None:
    d = datasets_dir()
    if not d.exists():
        return
    cutoff = time.time() - max_age_days * 86400
    for p in d.iterdir():
        if not p.is_dir() or p.name.startswith("."):
            continue
        ready = _ready_marker(p)
        try:
            if not ready.exists() or ready.stat().st_mtime < cutoff:
                ready.unlink(missing_ok=True)
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _is_partial(rel: str) -> bool:
    """Files still being written: hidden, or with a temp-file suffix."""
    name = rel.rsplit("/", 1)[-1]
    return (
        any(part.startswith(".") for part in rel.split("/"))
        or name.endswith((".tmp", ".partial", "~", ".lock"))
    )


class CheckpointWatcher:
    """Copies checkpoint files into the blob store while the job runs.

    A copy is kept only if the file didn't change while it was being copied.
    Files replaced by renaming (the safe way to save: write a .tmp, then
    os.replace) are taken right away; a file being rewritten in place is
    waited on until it settles, so a half-written checkpoint is never sent.
    """

    SETTLE_SECONDS = 2.0

    def __init__(self, root: Path, store: BlobStore, emit: Emit, servable: set, poll: float):
        self.root = root
        self.store = store
        self.emit = emit
        self.servable = servable
        self.poll = max(0.5, poll)
        self.synced: dict[str, tuple[tuple, str, int]] = {}  # rel -> (stat, hash, size)
        self._prev: dict[str, tuple] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self, initial: dict[str, str]) -> None:
        # Files restored from an earlier attempt count as synced already
        snap = self._scan()
        for rel, h in initial.items():
            if rel in snap:
                self.synced[rel] = (snap[rel], h, snap[rel][0])
        self._prev = snap
        self._thread.start()

    def _scan(self) -> dict[str, tuple]:
        """rel -> (size, mtime_ns, inode) of every finished-looking file."""
        out = {}
        for dirpath, _, files in os.walk(self.root):
            for name in files:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                if _is_partial(rel):
                    continue
                try:
                    st = os.lstat(full)  # never follow a symlink the job made
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                out[rel] = (st.st_size, st.st_mtime_ns, st.st_ino)
        return out

    def _sync(self, final: bool) -> None:
        snap = self._scan()
        now = time.time()
        for rel, st in sorted(snap.items()):
            if self.synced.get(rel, (None,))[0] == st:
                continue
            prev = self._prev.get(rel)
            # Replaced by a rename (new inode over an existing name): complete, take it now.
            # New or rewritten in place: wait until it has settled.
            renamed = prev is not None and prev[2] != st[2]
            if not final and not renamed and prev != st and now - st[1] / 1e9 < self.SETTLE_SECONDS:
                continue  # still being written
            try:
                h, size = self.store.put_file(rel, root=self.root)
                after = os.lstat(self.root / rel)
            except OSError:
                continue  # vanished, unreadable, or a symlink; try again next poll
            if not final and (after.st_size, after.st_mtime_ns, after.st_ino) != st:
                continue  # changed while we copied it
            self.synced[rel] = (st, h, size)
            self.servable.add(h)
            self.emit(b"C", json.dumps({"path": rel, "hash": h, "size": size}).encode())
        for rel in [r for r in self.synced if r not in snap]:
            del self.synced[rel]
            self.emit(b"C", json.dumps({"path": rel, "deleted": True}).encode())
        self._prev = snap

    def _loop(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                self._sync(final=False)
            except Exception:
                pass

    def finish(self) -> FileList:
        """Stop polling, take whatever is there now, and return the final state."""
        self._stop.set()
        self._thread.join()  # a large copy may be in progress; let it finish
        try:
            self._sync(final=True)
        except Exception:
            pass
        return {rel: [h, size] for rel, (_, h, size) in self.synced.items()}


class JobRunner:
    def __init__(
        self,
        config: HomieConfig,
        store: BlobStore,
        docker: Optional[ContainerExecutor],
        native: NativeExecutor,
        gpu_ok: bool,
    ):
        self.config = config
        self.store = store
        self.docker = docker
        self.native = native
        self.gpu_ok = gpu_ok

    def run(self, job: Job, emit: Emit, stop_reason: Callable[[], Optional[str]], servable: set) -> JobResult:
        start = time.time()
        jobdir = homie_dir() / "jobs" / job.job_id
        shutil.rmtree(jobdir, ignore_errors=True)
        workspace = jobdir / "work"
        ckpt_dir = jobdir / "checkpoints"
        home = jobdir / "home"
        for d in (workspace, ckpt_dir, home):
            d.mkdir(parents=True)
        os.chmod(jobdir, 0o700)  # the job's own folders are opened up below

        def status(phase: str, **extra) -> None:
            emit(b"S", json.dumps({"phase": phase, **extra}).encode())

        def log(line: str) -> None:
            status("building", log=line)

        def fail(code: str, message: str) -> JobResult:
            r = error_result(job.job_id, code, message)
            r.runtime_seconds = time.time() - start
            return r

        executor_name = job.runtime
        stop_watch = threading.Event()
        try:
            # The env id names a cached build; recompute it so nobody can plant
            # different packages under an id other jobs will reuse
            expected = env_id(job.runtime, job.image, job.requirements)
            if job.env_id != expected:
                return fail(ErrorCode.BAD_REQUEST, "environment id doesn't match its requirements")

            missing = self.store.missing(job.all_hashes())
            if missing:
                return fail(ErrorCode.MISSING_BLOBS, f"{len(missing)} file(s) weren't uploaded")

            # ---- environment ----------------------------------------
            status("preparing")
            if job.runtime == "docker":
                if self.docker is None:
                    return fail(ErrorCode.UNSUPPORTED, f"{self.config.name} has no Docker")
                if job.require_gpu and not self.gpu_ok:
                    return fail(ErrorCode.UNSUPPORTED, f"{self.config.name} can't pass an NVIDIA GPU to Docker")
                if job.requirements and not self.config.allow_builds:
                    from .envs import cached_docker_envs
                    if job.env_id not in cached_docker_envs(self.docker.client):
                        return fail(ErrorCode.UNSUPPORTED, f"{self.config.name} doesn't build environments")
                self.docker.ensure_image(job.image, log)
                image = ensure_docker_env(self.docker.client, job.image, job.requirements, job.env_id, log)
            else:
                if not self.config.allow_native_runs:
                    return fail(ErrorCode.UNSUPPORTED, f"{self.config.name} doesn't allow runs outside Docker")
                python = ensure_native_env(job.requirements, job.env_id, log)

            if stop_reason():
                return self._stopped(job, stop_reason(), start, {}, {})

            # ---- files ----------------------------------------------
            if job.runtime == "docker":
                workdir = self.docker.image_workdir(image)
                self.docker.seed_from_image(image, workdir, str(workspace))
            for rel, h in job.manifest.items():
                self.store.copy_out(h, workspace / rel)
            for rel, h in job.checkpoint_manifest.items():
                self.store.copy_out(h, ckpt_dir / rel)
            data_dir = None
            if job.data_manifest:
                data_dir = ensure_dataset(self.store, job.data_id, job.data_manifest)
            _open_permissions(str(workspace))
            _open_permissions(str(ckpt_dir))
            before = _snapshot(str(workspace))

            native = job.runtime == "native"
            env = dict(job.environment)
            env.update({
                "HOMIE_JOB_ID": job.job_id,
                "HOMIE_RUN_ID": job.run_id,
                "HOMIE_ATTEMPT": str(job.attempt),
                "HOMIE_RESUMED": "1" if job.checkpoint_manifest else "0",
                "HOMIE_CHECKPOINT_DIR": str(ckpt_dir) if native else CHECKPOINT_MOUNT,
            })
            if data_dir:
                env["HOMIE_DATA_DIR"] = str(data_dir) if native else DATA_MOUNT

            watcher = CheckpointWatcher(ckpt_dir, self.store, emit, servable, self.config.checkpoint_poll_seconds)
            watcher.start(job.checkpoint_manifest)
            timeout = self.config.container_timeout if self.config.container_timeout > 0 else None

            def on_output(stream: str, text: str) -> None:
                emit(b"O" if stream == "stdout" else b"E", text.encode("utf-8"))

            # A stop that lands just before the process exists would be missed: keep re-sending it
            def enforce_stop() -> None:
                executor = self.native if native else self.docker
                stopping = False
                while not stop_watch.wait(1.0):
                    reason = stop_reason()
                    if reason == "killed":
                        executor.kill_job(job.job_id)
                    elif reason == "preempted" and not stopping:
                        stopping = executor.stop(job.job_id, self.config.preempt_grace_seconds)

            threading.Thread(target=enforce_stop, daemon=True).start()
            status("running", runtime=job.runtime)

            if native:
                cwd = workspace / job.cwd if job.cwd else workspace
                exe = self.native.run(
                    job.job_id,
                    command_for(str(workspace / job.entry), job.args, python=str(python)),
                    str(cwd), env, str(home), on_output, timeout,
                )
            else:
                mounts = [(str(ckpt_dir), CHECKPOINT_MOUNT, "rw")]
                if data_dir:
                    mounts.append((str(data_dir), DATA_MOUNT, "ro"))
                cwd = f"{workdir}/{job.cwd}" if job.cwd else workdir
                exe = self.docker.run(
                    job.job_id, image,
                    command_for(f"{workdir}/{job.entry}", job.args),
                    str(workspace), workdir, cwd, mounts, env,
                    gpu=job.require_gpu, network=job.network and self.config.allow_network_jobs,
                    on_output=on_output, timeout=timeout,
                )
            stop_watch.set()

            # ---- results --------------------------------------------
            status("collecting")
            checkpoints = watcher.finish()
            outputs = self._collect_outputs(workspace, before, servable)
            servable.update(h for h, _ in checkpoints.values())

            reason = stop_reason()
            if reason == "preempted" and exe.exit_code == 0 and not exe.timed_out:
                reason = None  # it finished on its own during the grace period
            if reason:
                return self._stopped(job, reason, start, outputs, checkpoints, exe.exit_code)
            result = JobResult(
                job_id=job.job_id,
                exit_code=exe.exit_code,
                runtime_seconds=time.time() - start,
                outputs=outputs,
                checkpoints=checkpoints,
            )
            if exe.timed_out:
                result.error_code = ErrorCode.TIMEOUT
                result.error = f"Stopped after {self.config.container_timeout}s (time limit set by {self.config.name})"
            elif exe.oom:
                result.error_code = ErrorCode.OOM
                result.error = f"Out of memory ({self.config.name} allows {self.config.container_memory_limit})"
            elif exe.exit_code == 137:
                # SIGKILL from outside homie, e.g. 'homie kill --local' by the machine's owner
                result.error_code = ErrorCode.KILLED
                result.error = f"Stopped on {self.config.name} by its owner"
            return result

        except BuildError as e:
            return fail(ErrorCode.BUILD_FAILED, str(e))
        except Exception as e:
            name = type(e).__name__
            if name in ("ImageNotFound", "NotFound"):
                return fail(ErrorCode.BAD_REQUEST, f"Docker image not found: {job.image}")
            if name == "APIError" and "pull access denied" in str(e):
                return fail(ErrorCode.BAD_REQUEST, f"Docker image not found: {job.image}")
            return fail(ErrorCode.INTERNAL, f"{name}: {e}")
        finally:
            stop_watch.set()
            shutil.rmtree(jobdir, ignore_errors=True)

    def _stopped(self, job, reason, start, outputs, checkpoints, exit_code=-1) -> JobResult:
        if reason == "preempted":
            code, msg = ErrorCode.PREEMPTED, f"{self.config.name} is shutting down; checkpoints were saved"
        else:
            code, msg = ErrorCode.KILLED, "Killed"
        return JobResult(
            job_id=job.job_id, exit_code=exit_code if exit_code is not None else -1,
            runtime_seconds=time.time() - start, error=msg, error_code=code,
            outputs=outputs, checkpoints=checkpoints,
        )

    def _collect_outputs(self, workspace: Path, before: dict, servable: set) -> FileList:
        outputs: FileList = {}
        for rel, st in _snapshot(str(workspace)).items():
            if before.get(rel) == st:
                continue
            try:
                h, size = self.store.put_file(rel, root=workspace)
            except OSError:
                continue  # symlinks and other non-files are never sent back
            outputs[rel] = [h, size]
            servable.add(h)
        return outputs
