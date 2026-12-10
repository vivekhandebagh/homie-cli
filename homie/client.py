"""TCP client for submitting jobs to peers.

See worker.py for the wire protocol.
"""

import json
import socket
import time
from typing import Callable, Optional

from .config import HomieConfig
from .discovery import Peer
from .history import append_job_start, update_job_completion
from .jobs import (
    MAX_PAYLOAD_BYTES,
    Job,
    JobResult,
    compute_auth_hmac,
    deserialize_result,
    serialize_job,
)

# The worker sends a keepalive every 15s, so this much silence means the
# connection is gone, not that the job is quiet.
READ_TIMEOUT = 60.0
CONNECT_TIMEOUT = 10.0
RECONNECT_DELAY = 5.0
DEFAULT_RECONNECT_WINDOW = 600.0  # keep trying to re-attach for this long


class ConnectionLost(Exception):
    """The connection to the peer dropped before the job's result arrived."""


def _error_result(job_id: str, message: str) -> JobResult:
    return JobResult(job_id=job_id, exit_code=-1, stdout="", stderr="", error=message)


class Client:
    """Client for sending jobs to peer workers."""

    def __init__(self, config: HomieConfig):
        self.config = config

    def run_job(
        self,
        peer: Peer,
        job: Job,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_reconnect: Optional[Callable[[str], None]] = None,
        reconnect_window: float = DEFAULT_RECONNECT_WINDOW,
    ) -> JobResult:
        """
        Send a job to a peer and stream its output until it finishes.

        If the connection drops, the job keeps running on the peer and this
        re-attaches automatically for up to `reconnect_window` seconds. After
        that, `homie attach <job_id>` can still collect the result.
        """
        job_data = serialize_job(job, self.config.group_secret).encode()
        if len(job_data) > MAX_PAYLOAD_BYTES:
            mb = len(job_data) / (1024 * 1024)
            return _error_result(
                job.job_id,
                f"Job is {mb:.0f} MB after encoding; peers accept at most "
                f"{MAX_PAYLOAD_BYTES // (1024 * 1024)} MB. Bake large data into the Docker image instead.",
            )

        append_job_start(
            job_id=job.job_id,
            sender=job.sender,
            peer=peer.name,  # From mooch's perspective, peer is who's running it
            filename=job.filename,
            args=job.args,
            image=job.image,
            require_gpu=job.require_gpu,
            role="mooch",
        )

        received = [0]  # output chunks seen so far, for resuming
        try:
            sock = self._connect(peer)
        except OSError as e:
            return self._finish(job.job_id, _error_result(job.job_id, self._describe_connect_error(peer, e)))

        try:
            sock.sendall(b'J' + len(job_data).to_bytes(4, "big") + job_data)
            result = self._read_stream(sock, received, on_stdout, on_stderr)
        except (ConnectionLost, OSError):
            result = self._reattach_loop(
                peer, job.job_id, received, on_stdout, on_stderr, on_reconnect, reconnect_window
            )
        finally:
            sock.close()

        return self._finish(job.job_id, result)

    def attach(
        self,
        peer: Peer,
        job_id: str,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_reconnect: Optional[Callable[[str], None]] = None,
        reconnect_window: float = DEFAULT_RECONNECT_WINDOW,
    ) -> JobResult:
        """Re-attach to a job from the start of its output and wait for its result."""
        received = [0]
        result = self._reattach_loop(
            peer, job_id, received, on_stdout, on_stderr, on_reconnect, reconnect_window,
            first_delay=0,
        )
        return self._finish(job_id, result)

    # ------------------------------------------------------------------

    def _finish(self, job_id: str, result: JobResult) -> JobResult:
        """Record the job's outcome in local history."""
        update_job_completion(
            job_id=job_id,
            exit_code=result.exit_code,
            runtime_seconds=result.runtime_seconds,
            error=result.error,
            output_file_count=len(result.output_files),
        )
        return result

    def _connect(self, peer: Peer) -> socket.socket:
        sock = socket.create_connection((peer.ip, peer.port), timeout=CONNECT_TIMEOUT)
        sock.settimeout(READ_TIMEOUT)
        return sock

    @staticmethod
    def _describe_connect_error(peer: Peer, e: OSError) -> str:
        if isinstance(e, ConnectionRefusedError):
            return f"Connection refused by {peer.name} ({peer.ip}:{peer.port}) - is 'homie up' running there?"
        if isinstance(e, socket.timeout):
            return f"Timed out connecting to {peer.name} ({peer.ip}:{peer.port})"
        return f"Could not connect to {peer.name} ({peer.ip}:{peer.port}): {e}"

    def _reattach_loop(
        self,
        peer: Peer,
        job_id: str,
        received: list[int],
        on_stdout,
        on_stderr,
        on_reconnect,
        window: float,
        first_delay: float = RECONNECT_DELAY,
    ) -> JobResult:
        """Keep trying to re-attach until the result arrives or the window closes."""
        deadline = time.time() + window
        delay = first_delay
        last_error = "connection lost"
        while True:
            if delay:
                if on_reconnect:
                    on_reconnect(f"Connection to {peer.name} lost ({last_error}); retrying in {int(delay)}s...")
                time.sleep(delay)
            try:
                sock = self._connect(peer)
            except OSError as e:
                last_error = str(e) or type(e).__name__
            else:
                try:
                    payload = self._signed(job_id, {"job_id": job_id, "offset": received[0]})
                    sock.sendall(b'A' + len(payload).to_bytes(4, "big") + payload)
                    if on_reconnect and delay:
                        on_reconnect(f"Re-attached to {peer.name}")
                    return self._read_stream(sock, received, on_stdout, on_stderr)
                except (ConnectionLost, OSError) as e:
                    last_error = str(e) or type(e).__name__
                finally:
                    sock.close()

            delay = RECONNECT_DELAY
            if time.time() + delay > deadline:
                return _error_result(
                    job_id,
                    f"Lost connection to {peer.name} and could not re-attach ({last_error}). "
                    f"The job may still be running: collect it later with 'homie attach {job_id} -p {peer.name}'.",
                )

    def _read_stream(self, sock: socket.socket, received: list[int], on_stdout, on_stderr) -> JobResult:
        """Read O/E/H messages until the final R; raise ConnectionLost if it drops."""
        while True:
            msg_type = self._recv_or_lost(sock, 1)

            if msg_type == b'H':
                continue

            if msg_type in (b'O', b'E'):
                length = int.from_bytes(self._recv_or_lost(sock, 4), "big")
                data = self._recv_or_lost(sock, length) if length else b""
                received[0] += 1
                callback = on_stdout if msg_type == b'O' else on_stderr
                if callback:
                    callback(data.decode("utf-8", errors="replace"))
                continue

            if msg_type == b'R':
                length = int.from_bytes(self._recv_or_lost(sock, 4), "big")
                return deserialize_result(self._recv_or_lost(sock, length).decode())

            # Older workers send errors as a bare length-prefixed result
            length = int.from_bytes(msg_type + self._recv_or_lost(sock, 3), "big")
            if length > MAX_PAYLOAD_BYTES:
                raise ConnectionLost("unrecognized response from peer")
            return deserialize_result(self._recv_or_lost(sock, length).decode())

    def _recv_or_lost(self, sock: socket.socket, n: int) -> bytes:
        try:
            data = self._recv_exactly(sock, n)
        except socket.timeout:
            raise ConnectionLost(f"no data for {int(READ_TIMEOUT)}s")
        except OSError as e:
            raise ConnectionLost(str(e))
        if data is None:
            raise ConnectionLost("peer closed the connection")
        return data

    def _signed(self, subject: str, body: dict) -> bytes:
        """JSON payload signed with the group secret over `subject`."""
        timestamp = time.time()
        body = dict(body)
        body["requester"] = self.config.name
        body["auth"] = {
            "hmac": compute_auth_hmac(subject, timestamp, self.config.group_secret),
            "timestamp": timestamp,
        }
        return json.dumps(body).encode()

    def _recv_exactly(self, sock: socket.socket, n: int) -> Optional[bytes]:
        """Receive exactly n bytes from socket."""
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def kill_job(self, peer: Peer, job_id: str, timeout: int = 10) -> bool:
        """Ask a peer to kill a job you sent. Returns True if it was killed."""
        try:
            sock = socket.create_connection((peer.ip, peer.port), timeout=timeout)
        except OSError:
            return False
        try:
            payload = self._signed(job_id, {"job_id": job_id})
            sock.sendall(b'K' + len(payload).to_bytes(4, "big") + payload)
            return sock.recv(1) == b'1'
        except Exception:
            return False
        finally:
            sock.close()

    def list_jobs(self, peer: Peer, timeout: int = 10) -> Optional[list[dict]]:
        """List jobs on a peer (running and recently finished), or None on error."""
        try:
            sock = socket.create_connection((peer.ip, peer.port), timeout=timeout)
        except OSError:
            return None
        try:
            payload = self._signed("list", {})
            sock.sendall(b'L' + len(payload).to_bytes(4, "big") + payload)

            if sock.recv(1) != b'1':
                return None
            length_bytes = self._recv_exactly(sock, 4)
            if not length_bytes:
                return None
            response_data = self._recv_exactly(sock, int.from_bytes(length_bytes, "big"))
            if not response_data:
                return None
            return json.loads(response_data.decode()).get("jobs", [])
        except Exception:
            return None
        finally:
            sock.close()
