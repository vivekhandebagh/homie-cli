"""Talks to peers' workers: upload files, submit and follow jobs, fetch results.

See protocol.py for the wire format. The run supervisor (supervisor.py)
builds retries, rescheduling and checkpoint sync on top of these calls.
"""

import json
import socket
from typing import Callable, Iterator, Optional

from .blobs import BlobStore
from .config import HomieConfig
from .jobs import Job, JobResult
from .protocol import (
    CHUNK,
    ProtocolError,
    recv_exactly,
    recv_frame,
    recv_reply,
    send_frame,
    sign,
)

# The worker sends a keepalive every 15s, so this much silence means the
# connection is gone, not that the job is quiet.
READ_TIMEOUT = 35.0
CONNECT_TIMEOUT = 10.0


class ConnectionLost(Exception):
    """The connection to the peer dropped before the job's result arrived."""


class PeerError(Exception):
    """The peer refused a request."""

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code


def describe_connect_error(name: str, ip: str, port: int, e: OSError) -> str:
    if isinstance(e, ConnectionRefusedError):
        return f"connection refused by {name} ({ip}:{port}); is 'homie up' running there?"
    if isinstance(e, socket.timeout):
        return f"timed out connecting to {name} ({ip}:{port})"
    return f"could not connect to {name} ({ip}:{port}): {e}"


class Client:
    def __init__(self, config: HomieConfig):
        self.config = config

    # ------------------------------------------------------------------

    def _open(self, ip: str, port: int, kind: bytes, body: dict, timeout: float = CONNECT_TIMEOUT) -> socket.socket:
        sock = socket.create_connection((ip, port), timeout=timeout)
        try:
            sock.settimeout(READ_TIMEOUT)
            body = dict(body)
            body.setdefault("requester", self.config.name)
            send_frame(sock, kind, sign(body, self.config.group_secret))
        except Exception:
            sock.close()
            raise
        return sock

    def _call(self, peer, kind: bytes, body: dict, timeout: float = CONNECT_TIMEOUT) -> dict:
        """Request with a b'1'/b'0' + JSON reply; raises PeerError or OSError."""
        sock = self._open(peer.ip, peer.port, kind, body, timeout)
        try:
            ok, reply = recv_reply(sock)
        except ProtocolError as e:
            raise PeerError(f"{peer.name}: {e}")
        finally:
            sock.close()
        if not ok:
            raise PeerError(f"{peer.name}: {reply.get('error', 'refused')}", reply.get("code"))
        return reply

    # ------------------------------------------------------------------

    def info(self, ip: str, port: int, timeout: float = 3.0) -> Optional[dict]:
        """A peer's current status (same as its heartbeat), or None if unreachable."""
        try:
            sock = self._open(ip, port, b"I", {}, timeout)
        except OSError:
            return None
        try:
            sock.settimeout(timeout + 2)
            ok, reply = recv_reply(sock)
            return reply if ok else None
        except (OSError, ProtocolError, ValueError):
            return None
        finally:
            sock.close()

    def missing(self, peer, hashes: list[str]) -> list[str]:
        return self._call(peer, b"M", {"hashes": sorted(set(hashes))}).get("missing", [])

    def upload(
        self,
        peer,
        items: list[tuple[str, int, str]],
        progress: Callable[[int], None] = lambda _: None,
    ) -> None:
        """Send blobs (hash, size, local path). Raises PeerError if any arrive damaged."""
        if not items:
            return
        sock = self._open(peer.ip, peer.port, b"B", {"blobs": [{"hash": h, "size": s} for h, s, _ in items]})
        try:
            sock.settimeout(120.0)
            ok, reply = recv_reply(sock)
            if not ok:
                raise PeerError(f"{peer.name}: {reply.get('error', 'upload refused')}", reply.get("code"))
            for h, size, path in items:
                sent = 0
                with open(path, "rb") as f:
                    while sent < size:
                        chunk = f.read(min(CHUNK, size - sent))
                        if not chunk:
                            raise PeerError(f"{path} shrank while it was being sent")
                        sock.sendall(chunk)
                        sent += len(chunk)
                        progress(len(chunk))
            ok, reply = recv_reply(sock)
            if not ok:
                raise PeerError(f"{peer.name}: {len(reply.get('bad', []))} file(s) changed while being sent")
        except ProtocolError as e:
            raise PeerError(f"{peer.name}: {e}")
        finally:
            sock.close()

    def submit(self, peer, job: Job) -> socket.socket:
        """Send a job; returns the socket its events stream on (see events())."""
        return self._open(peer.ip, peer.port, b"J", {"job": job.to_dict()})

    def attach(self, peer, job_id: str, token: str, offset: int) -> socket.socket:
        return self._open(peer.ip, peer.port, b"A", {"job_id": job_id, "token": token, "offset": offset})

    def events(self, sock: socket.socket, received: list[int]) -> Iterator[tuple[str, object]]:
        """Yield (kind, data) until the result; raises ConnectionLost if the stream drops.

        kinds: out/err (str), status/checkpoint/note (dict), result (JobResult, last).
        received[0] counts events seen, to re-attach from the right place.
        """
        names = {b"O": "out", b"E": "err", b"S": "status", b"C": "checkpoint"}
        while True:
            kind = self._recv(sock, 1)
            if kind == b"H":
                continue
            data = self._recv_frame(sock)
            if kind in (b"O", b"E"):
                received[0] += 1
                yield names[kind], data.decode("utf-8", errors="replace")
            elif kind in (b"S", b"C"):
                received[0] += 1
                yield names[kind], json.loads(data.decode())
            elif kind == b"N":
                note = json.loads(data.decode())
                received[0] = int(note.get("skipped_to", received[0]))
                yield "note", note
            elif kind == b"R":
                yield "result", JobResult.from_dict(json.loads(data.decode()))
                return
            else:
                raise ConnectionLost(f"unexpected message {kind!r} from peer")

    def _recv(self, sock: socket.socket, n: int) -> bytes:
        try:
            data = recv_exactly(sock, n)
        except socket.timeout:
            raise ConnectionLost(f"no data for {int(READ_TIMEOUT)}s")
        except OSError as e:
            raise ConnectionLost(str(e) or type(e).__name__)
        if data is None:
            raise ConnectionLost("peer closed the connection")
        return data

    def _recv_frame(self, sock: socket.socket) -> bytes:
        try:
            data = recv_frame(sock)
        except socket.timeout:
            raise ConnectionLost(f"no data for {int(READ_TIMEOUT)}s")
        except (OSError, ProtocolError) as e:
            raise ConnectionLost(str(e) or type(e).__name__)
        if data is None:
            raise ConnectionLost("peer closed the connection")
        return data

    def fetch(self, peer, job_id: str, token: str, h: str, store: BlobStore) -> None:
        """Download one of a job's output/checkpoint blobs into store (raises on failure)."""
        if store.has(h):
            return
        sock = self._open(peer.ip, peer.port, b"G", {"job_id": job_id, "token": token, "hash": h})
        try:
            sock.settimeout(120.0)
            status = recv_exactly(sock, 1)
            if status == b"0":
                reply = json.loads((recv_frame(sock) or b"{}").decode())
                raise PeerError(f"{peer.name}: {reply.get('error', 'not available')}")
            if status != b"1":
                raise PeerError(f"{peer.name}: connection closed")
            size = int.from_bytes(recv_exactly(sock, 8) or b"\0" * 8, "big")
            if not store.put_stream(h, size, sock.recv):
                raise PeerError(f"{peer.name}: downloaded file was damaged")
        finally:
            sock.close()

    def kill_job(self, peer, job_id: str, token: str, timeout: int = 10) -> bool:
        """Ask a peer to kill a job you sent. Returns True if it was killed."""
        try:
            sock = self._open(peer.ip, peer.port, b"K", {"job_id": job_id, "token": token}, timeout)
        except OSError:
            return False
        try:
            return sock.recv(1) == b"1"
        except OSError:
            return False
        finally:
            sock.close()

    def list_jobs(self, peer, timeout: int = 10) -> Optional[list[dict]]:
        """Jobs on a peer (running and recently finished), or None on error."""
        try:
            return self._call(peer, b"L", {}, timeout).get("jobs", [])
        except (OSError, PeerError, ProtocolError, ValueError):
            return None
