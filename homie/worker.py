"""TCP worker daemon: receives files and jobs from peers and runs them.

See protocol.py for the wire format. Jobs run in their own thread,
independent of any connection. Output is buffered on the job, so a client
that loses its connection can re-attach and continue from the last event it
saw; a finished job's result and files stay available for
`result_retention` seconds.
"""

import json
import os
import shutil
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .blobs import BlobStore
from .config import HomieConfig, homie_dir
from .container import ContainerConfig, ContainerExecutor
from .envs import cached_docker_envs, cached_native_envs
from .history import append_job_start, update_job_completion
from .jobs import Job, JobResult, error_result
from .native import NativeExecutor
from .protocol import (
    PROTO_VERSION,
    AuthError,
    ErrorCode,
    ProtocolError,
    is_hash,
    recv_exactly,
    recv_frame,
    send_frame,
    send_reply,
    verify,
)
from .runner import JobRunner, cached_datasets, prune_datasets
from .utils import get_apple_gpu, get_local_ip, get_system_stats

KEEPALIVE_INTERVAL = 15.0  # seconds without output before sending 'H'
MAX_BUFFER_BYTES = 32 * 1024 * 1024  # output kept per job for re-attaching
DISK_MARGIN = 2 * 1024 ** 3  # never fill the disk past this much free space
ADVERTISE_MAX = 24  # cached env/dataset ids announced in heartbeats


class LockedSet:
    """A set shared between a job's threads and request handlers."""

    def __init__(self):
        self._items: set = set()
        self._lock = threading.Lock()

    def add(self, item) -> None:
        with self._lock:
            self._items.add(item)

    def update(self, items) -> None:
        items = list(items)
        with self._lock:
            self._items.update(items)

    def __contains__(self, item) -> bool:
        with self._lock:
            return item in self._items

    def snapshot(self) -> set:
        with self._lock:
            return set(self._items)


@dataclass
class RunningJob:
    """A job on this worker: its buffered events and, once done, its result."""

    job: Job
    start_time: float = field(default_factory=time.time)
    events: list[tuple[bytes, bytes]] = field(default_factory=list)
    dropped: int = 0  # events trimmed from the front of the buffer
    buffered_bytes: int = 0
    result: Optional[JobResult] = None
    finished_at: Optional[float] = None
    stop_reason: Optional[str] = None  # "killed" or "preempted"
    watchers: int = 0  # connections currently streaming this job
    servable: LockedSet = field(default_factory=LockedSet)  # blob hashes the sender may download
    cond: threading.Condition = field(default_factory=threading.Condition)

    @property
    def done(self) -> bool:
        return self.result is not None

    def add(self, kind: bytes, data: bytes) -> None:
        with self.cond:
            self.events.append((kind, data))
            self.buffered_bytes += len(data)
            # Drop the oldest events once the buffer is large (the final
            # result still lists every checkpoint)
            while self.buffered_bytes > MAX_BUFFER_BYTES and len(self.events) > 1:
                _, d = self.events.pop(0)
                self.dropped += 1
                self.buffered_bytes -= len(d)
            self.cond.notify_all()

    def finish(self, result: JobResult) -> None:
        with self.cond:
            self.result = result
            self.finished_at = time.time()
            self.cond.notify_all()


class Worker:
    """TCP server that receives and executes jobs from peers."""

    def __init__(
        self,
        config: HomieConfig,
        on_job_started: Optional[Callable[[Job], None]] = None,
        on_job_completed: Optional[Callable[[JobResult], None]] = None,
        on_status_changed: Optional[Callable[[str], None]] = None,
    ):
        self.config = config
        self.on_job_started = on_job_started
        self.on_job_completed = on_job_completed
        self.on_status_changed = on_status_changed

        self.store = BlobStore(homie_dir() / "cache" / "blobs")
        self._executor = ContainerExecutor(
            ContainerConfig(
                cpu_limit=config.container_cpu_limit,
                memory_limit=config.container_memory_limit,
                timeout=config.container_timeout,
                network_mode=config.container_network,
                pids_limit=config.container_pids_limit,
            ),
            worker_name=config.name,
        )
        self._native = NativeExecutor()
        self.docker_ok: Optional[bool] = None
        self.gpu_ok: Optional[bool] = None
        self._apple_gpu = get_apple_gpu()

        self._jobs: dict[str, RunningJob] = {}  # running and recently finished
        self._lock = threading.Lock()
        self._running = False
        self._draining = False
        self._server_socket: Optional[socket.socket] = None
        self._server_thread: Optional[threading.Thread] = None
        self._caps_cache: tuple[float, list, list] = (0.0, [], [])

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def probe(self) -> None:
        """Check what this machine can run (Docker, NVIDIA passthrough)."""
        if self.docker_ok is None:
            # HOMIE_DISABLE_DOCKER makes this peer native-only (tests, Docker-less Macs)
            self.docker_ok = not os.environ.get("HOMIE_DISABLE_DOCKER") and self._executor.is_available()
        if self.gpu_ok is None:
            self.gpu_ok = bool(self.docker_ok and self._executor.has_gpu_support())

    def start(self) -> None:
        """Start the worker server."""
        if self._running:
            return
        self.probe()
        if self.docker_ok:
            self._executor.cleanup_orphans()

        self._running = True
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_socket.bind(("", self.config.worker_port))
        self._server_socket.listen(16)
        self._server_socket.settimeout(1.0)

        self._server_thread = threading.Thread(target=self._server_loop, daemon=True)
        self._server_thread.start()

    def stop(self) -> None:
        """Stop accepting connections (see drain() to stop jobs gracefully first)."""
        self._running = False
        if self._server_socket:
            self._server_socket.close()

    def drain(self, grace: Optional[int] = None, on_progress: Callable[[str], None] = lambda _: None) -> None:
        """Stop running jobs gracefully so their senders can resume them elsewhere.

        Jobs get SIGTERM and `grace` seconds to save a checkpoint; their final
        checkpoints are synced and their senders told they were preempted.
        """
        grace = self.config.preempt_grace_seconds if grace is None else grace
        self._draining = True
        self._notify_status()
        running = self.get_running_jobs()
        if not running:
            return
        on_progress(f"Stopping {len(running)} job(s); they get {grace}s to save checkpoints...")
        for state in running:
            state.stop_reason = "preempted"
        deadline = time.time() + grace + 60
        for state in running:
            with state.cond:
                while not state.done and time.time() < deadline:
                    state.cond.wait(timeout=1.0)
        # Senders still connected are downloading the final checkpoints; wait for them
        if any(s.watchers for s in running):
            on_progress("Waiting for senders to collect the final checkpoints...")
        deadline = time.time() + 300
        for state in running:
            with state.cond:
                while state.watchers and time.time() < deadline:
                    state.cond.wait(timeout=1.0)

    def is_docker_available(self) -> bool:
        self.probe()
        return bool(self.docker_ok)

    def has_gpu_support(self) -> bool:
        self.probe()
        return bool(self.gpu_ok)

    def get_running_jobs(self) -> list[RunningJob]:
        with self._lock:
            return [j for j in self._jobs.values() if not j.done]

    def kill_job(self, job_id: str) -> bool:
        """Kill a job running on this worker (local call; a run id matches its attempts)."""
        with self._lock:
            states = [
                s for jid, s in self._jobs.items()
                if not s.done and (jid == job_id or jid.startswith(job_id + "."))
            ]
        for s in states:
            s.stop_reason = "killed"
            self._executor.kill_job(s.job.job_id)
            self._native.kill_job(s.job.job_id)
        return bool(states)

    @property
    def status(self) -> str:
        if self._draining:
            return "draining"
        running = len(self.get_running_jobs())
        return "busy" if running >= max(1, self.config.max_concurrent_jobs) else "idle"

    def _notify_status(self) -> None:
        if self.on_status_changed:
            self.on_status_changed(self.status)

    def _cached_ids(self) -> tuple[list, list]:
        ts, envs, datasets = self._caps_cache
        if time.time() - ts > 30:
            envs = cached_native_envs()
            if self.docker_ok:
                envs = sorted(set(envs) | set(cached_docker_envs(self._executor.client)))
            datasets = cached_datasets()
            self._caps_cache = (time.time(), envs, datasets)
        return envs[:ADVERTISE_MAX], datasets[:ADVERTISE_MAX]

    def status_info(self) -> dict:
        """What this peer offers right now; sent in heartbeats and to 'I' requests."""
        self.probe()
        stats = get_system_stats()
        envs, datasets = self._cached_ids()
        if stats.gpu_count:
            accelerator, gpu_name = "cuda", stats.gpu_name
        elif self._apple_gpu:
            accelerator, gpu_name = "mps", self._apple_gpu
        else:
            accelerator, gpu_name = None, None
        return {
            "name": self.config.name,
            "ip": get_local_ip(),
            "port": self.config.worker_port,
            "proto": PROTO_VERSION,
            "status": self.status,
            "cpu_percent_used": stats.cpu_percent_used,
            "cpu_count": stats.cpu_count,
            "ram_free_gb": round(stats.ram_free_gb, 2),
            "ram_total_gb": round(stats.ram_total_gb, 2),
            "cpu_limit": self.config.container_cpu_limit,
            "mem_limit": self.config.container_memory_limit,
            "timeout": self.config.container_timeout,
            "gpu_name": gpu_name,
            "gpu_count": stats.gpu_count,
            "gpu_memory_free_gb": round(stats.gpu_memory_free_gb, 2) if stats.gpu_memory_free_gb else None,
            "gpu_memory_total_gb": round(stats.gpu_memory_total_gb, 2) if stats.gpu_memory_total_gb else None,
            "accelerator": accelerator,
            "docker": bool(self.docker_ok),
            "gpu_passthrough": bool(self.gpu_ok),
            "native": self.config.allow_native_runs,
            "network_jobs": self.config.allow_network_jobs,
            "builds": self.config.allow_builds,
            "envs": envs,
            "datasets": datasets,
            "running": len(self.get_running_jobs()),
            "max_jobs": self.config.max_concurrent_jobs,
        }

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------

    def _server_loop(self) -> None:
        last_purge = time.time()
        while self._running:
            if time.time() - last_purge > 60:
                self._purge_finished()
                last_purge = time.time()
            try:
                conn, addr = self._server_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._running:
                    return
                continue
            threading.Thread(target=self._handle_connection, args=(conn,), daemon=True).start()

    def _purge_finished(self) -> None:
        cutoff = time.time() - self.config.result_retention
        with self._lock:
            for job_id in [
                jid for jid, j in self._jobs.items()
                if j.finished_at is not None and j.finished_at < cutoff
            ]:
                del self._jobs[job_id]

    def _handle_connection(self, conn: socket.socket) -> None:
        handlers = {
            b"J": self._handle_job,
            b"A": self._handle_attach,
            b"M": self._handle_missing,
            b"B": self._handle_upload,
            b"G": self._handle_download,
            b"K": self._handle_kill,
            b"L": self._handle_list,
            b"I": self._handle_info,
        }
        try:
            conn.settimeout(60.0)
            kind = recv_exactly(conn, 1)
            if not kind:
                return
            handler = handlers.get(kind)
            data = recv_frame(conn)
            if data is None:
                return
            if handler is None:
                self._send_result(conn, error_result("error", ErrorCode.VERSION, f"Unknown request {kind!r}; update homie on both machines"))
                return
            try:
                body = verify(data, self.config.group_secret)
            except AuthError as e:
                if kind in (b"J", b"A"):
                    code = ErrorCode.VERSION if "older homie" in str(e) else ErrorCode.AUTH
                    self._send_result(conn, error_result("error", code, f"{self.config.name}: {e}"))
                else:
                    send_reply(conn, False, {"error": str(e)})
                return
            handler(conn, body)
        except (OSError, ProtocolError):
            pass
        except Exception as e:
            try:
                self._send_result(conn, error_result("error", ErrorCode.INTERNAL, f"Worker error: {e}"))
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _send_result(self, conn: socket.socket, result: JobResult) -> None:
        send_frame(conn, b"R", json.dumps(result.to_dict()).encode())

    def _job_for(self, body: dict) -> Optional[RunningJob]:
        """The job a request names, if the request carries that job's token.

        Names are only claims; the token is known just to the job's sender.
        """
        import hmac
        with self._lock:
            state = self._jobs.get(str(body.get("job_id")))
        if state is None or not hmac.compare_digest(str(body.get("token", "")), state.job.token):
            return None
        return state

    def _handle_job(self, conn: socket.socket, body: dict) -> None:
        try:
            job = Job.from_dict(body.get("job") or {})
        except ValueError as e:
            self._send_result(conn, error_result("error", ErrorCode.BAD_REQUEST, str(e)))
            return

        with self._lock:
            if job.job_id in self._jobs:
                self._send_result(conn, error_result(job.job_id, ErrorCode.BAD_REQUEST, f"Job {job.job_id} already exists on this peer"))
                return
            if self._draining:
                self._send_result(conn, error_result(job.job_id, ErrorCode.DRAINING, f"{self.config.name} is shutting down"))
                return
            running = sum(1 for j in self._jobs.values() if not j.done)
            if running >= max(1, self.config.max_concurrent_jobs):
                self._send_result(conn, error_result(job.job_id, ErrorCode.BUSY, f"{self.config.name} is busy ({running} job(s) running)"))
                return
            state = RunningJob(job=job)
            self._jobs[job.job_id] = state

        self._notify_status()
        threading.Thread(target=self._run_job, args=(state,), daemon=True).start()
        self._stream_job(conn, state, offset=0)

    def _handle_attach(self, conn: socket.socket, body: dict) -> None:
        state = self._job_for(body)
        if state is None:
            self._send_result(conn, error_result(
                str(body.get("job_id")), ErrorCode.NOT_FOUND,
                f"Job {body.get('job_id')} not found on {self.config.name}",
            ))
            return
        try:
            offset = max(0, int(body.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0
        self._stream_job(conn, state, offset)

    def _stream_job(self, conn: socket.socket, state: RunningJob, offset: int) -> None:
        """Send events from `offset` on, keepalives while quiet, then the result.

        Offsets count every event the job ever produced, including ones
        trimmed from the buffer. Returns quietly if the client goes away.
        """
        idx = offset
        with state.cond:
            state.watchers += 1
        try:
            while True:
                with state.cond:
                    end = state.dropped + len(state.events)
                    if idx >= end and not state.done:
                        state.cond.wait(timeout=KEEPALIVE_INTERVAL)
                        end = state.dropped + len(state.events)
                    start = max(idx, state.dropped)
                    pending = state.events[start - state.dropped:]
                    done = state.done
                if pending:
                    if start > idx:
                        # Tell the client its offset moved past events it will never see
                        send_frame(conn, b"N", json.dumps({"skipped_to": start, "skipped": start - idx}).encode())
                    for kind, data in pending:
                        send_frame(conn, kind, data)
                    idx = start + len(pending)
                elif not done:
                    conn.sendall(b"H")
                if done:
                    self._send_result(conn, state.result)
                    # The sender closes once it has downloaded the job's files;
                    # a draining worker waits for that before going offline.
                    conn.settimeout(300.0)
                    try:
                        conn.recv(1)
                    except OSError:
                        pass
                    return
        except OSError:
            return  # client disconnected; it can re-attach later
        finally:
            with state.cond:
                state.watchers -= 1
                state.cond.notify_all()

    def _handle_missing(self, conn: socket.socket, body: dict) -> None:
        hashes = body.get("hashes")
        if not isinstance(hashes, list) or not all(is_hash(h) for h in hashes):
            send_reply(conn, False, {"error": "bad hash list"})
            return
        send_reply(conn, True, {"missing": self.store.missing(hashes)})

    def _handle_upload(self, conn: socket.socket, body: dict) -> None:
        blobs = body.get("blobs")
        try:
            items = [(str(b["hash"]), int(b["size"])) for b in blobs]
        except (TypeError, KeyError, ValueError):
            send_reply(conn, False, {"error": "bad blob list"})
            return
        if not all(is_hash(h) and size >= 0 for h, size in items):
            send_reply(conn, False, {"error": "bad blob list"})
            return
        total = sum(size for _, size in items)
        free = shutil.disk_usage(self.store.root).free
        if total > free - DISK_MARGIN:
            send_reply(conn, False, {"error": f"{self.config.name} is low on disk space", "code": ErrorCode.DISK_FULL})
            return
        send_reply(conn, True, {"go": True})
        conn.settimeout(120.0)
        bad = []
        for h, size in items:
            if not self.store.put_stream(h, size, conn.recv):
                bad.append(h)
        send_reply(conn, not bad, {"stored": len(items) - len(bad), "bad": bad})

    def _handle_download(self, conn: socket.socket, body: dict) -> None:
        state = self._job_for(body)
        h = body.get("hash")
        if state is None or h not in state.servable or not self.store.has(h):
            send_reply(conn, False, {"error": "not available"})
            return
        path = self.store.path(h)
        size = path.stat().st_size
        conn.settimeout(120.0)
        conn.sendall(b"1" + size.to_bytes(8, "big"))
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                conn.sendall(chunk)

    def _handle_kill(self, conn: socket.socket, body: dict) -> None:
        state = self._job_for(body)
        if state is None or state.done:
            conn.sendall(b"0")
            return
        state.stop_reason = "killed"
        self._executor.kill_job(state.job.job_id)
        self._native.kill_job(state.job.job_id)
        conn.sendall(b"1")

    def _handle_list(self, conn: socket.socket, body: dict) -> None:
        with self._lock:
            jobs = [
                {
                    "job_id": jid,
                    "run_id": s.job.run_id,
                    "sender": s.job.sender,
                    "filename": s.job.entry,
                    "start_time": s.start_time,
                    "status": "finished" if s.done else "running",
                }
                for jid, s in self._jobs.items()
            ]
        send_reply(conn, True, {"jobs": jobs})

    def _handle_info(self, conn: socket.socket, body: dict) -> None:
        send_reply(conn, True, self.status_info())

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def _run_job(self, state: RunningJob) -> None:
        job = state.job
        try:
            append_job_start(
                job_id=job.job_id,
                sender=job.sender,
                peer=job.sender,  # from the plug's side, the peer is the sender
                filename=job.entry,
                args=job.args,
                image=job.image,
                require_gpu=job.require_gpu,
                role="plug",
            )
        except Exception:
            pass
        result = error_result(job.job_id, ErrorCode.INTERNAL, "worker error before the job started")
        try:
            if self.on_job_started:
                self.on_job_started(job)
            runner = JobRunner(
                self.config, self.store,
                self._executor if self.docker_ok else None,
                self._native, bool(self.gpu_ok),
            )
            result = runner.run(job, state.add, lambda: state.stop_reason, state.servable)
        except Exception as e:
            result = error_result(job.job_id, ErrorCode.INTERNAL, str(e))
        finally:
            # Whatever happens, the sender gets a result and the slot frees up
            state.finish(result)
        for hook in (
            lambda: update_job_completion(
                job_id=job.job_id, exit_code=result.exit_code, runtime_seconds=result.runtime_seconds,
                error=result.error, output_file_count=len(result.outputs),
            ),
            lambda: self.on_job_completed and self.on_job_completed(result),
            self._notify_status,
            self._prune,
        ):
            try:
                hook()
            except Exception:
                pass

    def _prune(self) -> None:
        from .runs import live_run_hashes
        with self._lock:
            states = list(self._jobs.values())
        keep = set()
        for s in states:
            keep |= s.servable.snapshot()
            if not s.done:
                keep |= s.job.all_hashes()
        keep |= live_run_hashes()  # this machine's own runs share the store
        self.store.prune(int(self.config.cache_max_gb * 1024 ** 3), keep)
        prune_datasets()
