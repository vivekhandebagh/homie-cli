"""TCP worker daemon for receiving and executing jobs.

Wire protocol (all lengths are 4-byte big-endian):

  client -> worker, first byte picks the request:
    J <len> <job json>        submit a job, then stream it (see below)
    A <len> <attach json>     re-attach to a job's stream from an offset
    K <len> <kill json>       kill a job          -> b'1' / b'0'
    L <len> <list json>       list jobs           -> b'1' <len> <json> / b'0'

  worker -> client while streaming a job:
    O <len> <bytes>           stdout chunk
    E <len> <bytes>           stderr chunk
    H                         keepalive, sent when there's been no output for a while
    R <len> <result json>     final result (also used for errors); stream ends

Jobs run in their own thread, independent of any connection. Output is
buffered on the job, so a client that loses its connection can re-attach (A)
and continue from the last chunk it saw, and a finished job's result stays
available for `result_retention` seconds.
"""

import json
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .config import HomieConfig
from .container import ContainerConfig, ContainerExecutor, OutputChunk
from .history import append_job_start, update_job_completion
from .jobs import (
    MAX_PAYLOAD_BYTES,
    Job,
    JobResult,
    deserialize_job,
    serialize_result,
    verify_auth_hmac,
)

KEEPALIVE_INTERVAL = 15.0  # seconds without output before sending 'H'
AUTH_MAX_AGE = 300  # seconds a signed request stays valid


@dataclass
class RunningJob:
    """A job on this worker: its buffered output and, once done, its result."""

    job: Job
    start_time: float = field(default_factory=time.time)
    events: list[tuple[bytes, bytes]] = field(default_factory=list)  # (b'O'|b'E', data)
    result: Optional[JobResult] = None
    finished_at: Optional[float] = None
    cond: threading.Condition = field(default_factory=threading.Condition)

    @property
    def done(self) -> bool:
        return self.result is not None

    def add_output(self, kind: bytes, data: bytes) -> None:
        with self.cond:
            self.events.append((kind, data))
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

        self._executor = ContainerExecutor(
            ContainerConfig(
                cpu_limit=config.container_cpu_limit,
                memory_limit=config.container_memory_limit,
                timeout=config.container_timeout,
                network_mode=config.container_network,
                pids_limit=config.container_pids_limit,
            )
        )

        self._jobs: dict[str, RunningJob] = {}  # running and recently finished
        self._lock = threading.Lock()
        self._running = False
        self._server_socket: Optional[socket.socket] = None
        self._server_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the worker server."""
        if self._running:
            return

        self._running = True

        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_socket.bind(("", self.config.worker_port))
        self._server_socket.listen(5)
        self._server_socket.settimeout(1.0)

        self._server_thread = threading.Thread(target=self._server_loop, daemon=True)
        self._server_thread.start()

    def stop(self) -> None:
        """Stop the worker server."""
        self._running = False
        if self._server_socket:
            self._server_socket.close()

    def is_docker_available(self) -> bool:
        """Check if Docker is available for execution."""
        return self._executor.is_available()

    def has_gpu_support(self) -> bool:
        """Check if GPU support is available."""
        return self._executor.has_gpu_support()

    def get_running_jobs(self) -> list[RunningJob]:
        """Get list of currently running jobs."""
        with self._lock:
            return [j for j in self._jobs.values() if not j.done]

    def kill_job(self, job_id: str) -> bool:
        """Kill a job running on this worker (local call)."""
        return self._executor.kill_job(job_id)

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------

    def _server_loop(self) -> None:
        """Accept incoming connections."""
        last_purge = time.time()
        while self._running:
            if time.time() - last_purge > 60:
                self._purge_finished()
                last_purge = time.time()
            try:
                conn, addr = self._server_socket.accept()
                thread = threading.Thread(
                    target=self._handle_connection,
                    args=(conn, addr),
                    daemon=True,
                )
                thread.start()
            except socket.timeout:
                continue
            except Exception:
                pass

    def _purge_finished(self) -> None:
        """Forget finished jobs older than the retention window."""
        cutoff = time.time() - self.config.result_retention
        with self._lock:
            for job_id in [
                jid for jid, j in self._jobs.items()
                if j.finished_at is not None and j.finished_at < cutoff
            ]:
                del self._jobs[job_id]

    def _handle_connection(self, conn: socket.socket, addr: tuple) -> None:
        """Handle a single client connection."""
        try:
            conn.settimeout(30.0)

            msg_type = _recv_exactly(conn, 1)
            if not msg_type:
                return

            if msg_type == b'J':
                self._handle_job_submission(conn)
            elif msg_type == b'A':
                self._handle_attach(conn)
            elif msg_type == b'K':
                self._handle_kill_request(conn)
            elif msg_type == b'L':
                self._handle_list_request(conn)
            else:
                self._send_error(conn, f"Unknown message type: {msg_type}")

        except Exception as e:
            try:
                self._send_error(conn, f"Worker error: {e}")
            except Exception:
                pass
        finally:
            conn.close()

    def _recv_payload(self, conn: socket.socket) -> Optional[bytes]:
        """Read a length-prefixed payload, refusing oversized ones."""
        length_bytes = _recv_exactly(conn, 4)
        if not length_bytes:
            return None
        length = int.from_bytes(length_bytes, "big")
        if length > MAX_PAYLOAD_BYTES:
            self._send_error(conn, f"Job payload too large ({length // (1024 * 1024)} MB, limit {MAX_PAYLOAD_BYTES // (1024 * 1024)} MB)")
            return None
        return _recv_exactly(conn, length)

    def _handle_job_submission(self, conn: socket.socket) -> None:
        """Accept a job, start it in the background, and stream it to this connection."""
        job_data = self._recv_payload(conn)
        if not job_data:
            return

        try:
            job = deserialize_job(job_data.decode(), self.config.group_secret)
        except (ValueError, KeyError) as e:
            self._send_error(conn, str(e))
            return

        with self._lock:
            if job.job_id in self._jobs:
                self._send_error(conn, f"Job {job.job_id} already exists on this peer")
                return
            running = sum(1 for j in self._jobs.values() if not j.done)
            if running >= max(1, self.config.max_concurrent_jobs):
                self._send_error(conn, f"{self.config.name} is busy ({running} job(s) running). Try another peer or wait.")
                return
            state = RunningJob(job=job)
            self._jobs[job.job_id] = state
            now_busy = running + 1 >= max(1, self.config.max_concurrent_jobs)

        if now_busy and self.on_status_changed:
            self.on_status_changed("busy")

        threading.Thread(target=self._run_job, args=(state,), daemon=True).start()
        self._stream_job(conn, state, offset=0)

    def _handle_attach(self, conn: socket.socket) -> None:
        """Re-attach to a running or recently finished job."""
        payload_data = self._recv_payload(conn)
        if not payload_data:
            return
        try:
            payload = json.loads(payload_data.decode())
            job_id = payload["job_id"]
            requester = payload["requester"]
            offset = max(0, int(payload.get("offset", 0)))
            auth = payload["auth"]
        except (ValueError, KeyError, TypeError):
            self._send_error(conn, "Malformed attach request")
            return

        if not self._check_auth(job_id, auth):
            self._send_error(conn, "Attach authentication failed")
            return

        with self._lock:
            state = self._jobs.get(job_id)
        if state is None:
            self._send_error(conn, f"Job {job_id} not found on {self.config.name} (finished results are kept for {self.config.result_retention // 60} min)")
            return
        if requester != state.job.sender:
            self._send_error(conn, "Only the job's sender can attach to it")
            return

        self._stream_job(conn, state, offset)

    def _stream_job(self, conn: socket.socket, state: RunningJob, offset: int) -> None:
        """Send a job's output from `offset`, keepalives while it's quiet, then its result.

        Returns quietly if the client goes away; the job keeps running.
        """
        idx = offset
        try:
            while True:
                with state.cond:
                    if idx >= len(state.events) and not state.done:
                        state.cond.wait(timeout=KEEPALIVE_INTERVAL)
                    # Read together under the lock: if done, `pending` holds
                    # every chunk produced before the result.
                    pending = state.events[idx:]
                    done = state.done

                if pending:
                    for kind, data in pending:
                        conn.sendall(kind + len(data).to_bytes(4, "big") + data)
                    idx += len(pending)
                elif not done:
                    conn.sendall(b'H')

                if done:
                    result_data = serialize_result(state.result).encode()
                    conn.sendall(b'R' + len(result_data).to_bytes(4, "big") + result_data)
                    return
        except OSError:
            return  # client disconnected; it can re-attach later

    def _check_auth(self, subject: str, auth: dict) -> bool:
        try:
            timestamp = float(auth["timestamp"])
            if abs(time.time() - timestamp) > AUTH_MAX_AGE:
                return False
            return verify_auth_hmac(subject, timestamp, auth["hmac"], self.config.group_secret)
        except (KeyError, TypeError, ValueError):
            return False

    def _handle_kill_request(self, conn: socket.socket) -> None:
        """Handle a kill request."""
        payload_data = self._recv_payload(conn)
        if not payload_data:
            return

        try:
            payload = json.loads(payload_data.decode())
            job_id = payload["job_id"]
            requester = payload["requester"]

            if not self._check_auth(job_id, payload["auth"]):
                conn.sendall(b'0')
                return

            with self._lock:
                state = self._jobs.get(job_id)

            # Only the original sender can kill a job remotely
            if not state or state.done or requester != state.job.sender:
                conn.sendall(b'0')
                return

            success = self._executor.kill_job(job_id)
            conn.sendall(b'1' if success else b'0')

        except Exception:
            conn.sendall(b'0')

    def _handle_list_request(self, conn: socket.socket) -> None:
        """Handle a list jobs request."""
        payload_data = self._recv_payload(conn)
        if not payload_data:
            return

        try:
            payload = json.loads(payload_data.decode())
            if not self._check_auth("list", payload["auth"]):
                conn.sendall(b'0')
                return

            with self._lock:
                jobs_info = [
                    {
                        "job_id": job_id,
                        "sender": state.job.sender,
                        "filename": state.job.filename,
                        "start_time": state.start_time,
                        "status": "finished" if state.done else "running",
                    }
                    for job_id, state in self._jobs.items()
                ]

            response = json.dumps({"jobs": jobs_info}).encode()
            conn.sendall(b'1' + len(response).to_bytes(4, "big") + response)

        except Exception:
            conn.sendall(b'0')

    def _send_error(self, conn: socket.socket, message: str) -> None:
        """Send an error as a final result message."""
        result = JobResult(
            job_id="error",
            exit_code=-1,
            stdout="",
            stderr="",
            error=message,
        )
        result_data = serialize_result(result).encode()
        conn.sendall(b'R' + len(result_data).to_bytes(4, "big") + result_data)

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def _run_job(self, state: RunningJob) -> None:
        """Run a job to completion, independent of any client connection."""
        job = state.job

        append_job_start(
            job_id=job.job_id,
            sender=job.sender,
            peer=job.sender,  # From plug's perspective, peer is the sender
            filename=job.filename,
            args=job.args,
            image=job.image,
            require_gpu=job.require_gpu,
            role="plug",
        )

        if self.on_job_started:
            self.on_job_started(job)

        def on_output(chunk: OutputChunk) -> None:
            kind = b'O' if chunk.stream == "stdout" else b'E'
            state.add_output(kind, chunk.data.encode("utf-8"))

        try:
            result = self._executor.execute_streaming(job, on_output)
        except Exception as e:
            result = JobResult(
                job_id=job.job_id, exit_code=-1, stdout="", stderr="", error=str(e)
            )

        update_job_completion(
            job_id=job.job_id,
            exit_code=result.exit_code,
            runtime_seconds=result.runtime_seconds,
            error=result.error,
            output_file_count=len(result.output_files),
        )

        state.finish(result)

        if self.on_job_completed:
            self.on_job_completed(result)

        with self._lock:
            running = sum(1 for j in self._jobs.values() if not j.done)
        if running < max(1, self.config.max_concurrent_jobs) and self.on_status_changed:
            self.on_status_changed("idle")


def _recv_exactly(conn: socket.socket, n: int) -> Optional[bytes]:
    """Receive exactly n bytes from socket."""
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data
