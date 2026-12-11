"""Wire protocol shared by the worker and its clients.

Every request is one type byte, then a 4-byte big-endian length, then a signed
JSON envelope (see `sign`). Blob bytes travel raw after the envelope, with
their sizes given inside it.

  J  submit a job and stream it        A  re-attach to a job's stream
  M  which of these blobs are missing  B  upload blobs
  G  download a job's output blob      K  kill a job
  L  list jobs

While a job streams, the worker sends:

  O <len> <bytes>   stdout              E <len> <bytes>   stderr
  S <len> <json>    status / build log  C <len> <json>    checkpoint saved
  N <len> <json>    events were skipped (buffer trimmed); {"skipped_to": offset}
  H                 keepalive           R <len> <json>    final result; stream ends

Replies to M, L: b'1' <len> <json>, or b'0' <len> <json error>.
Replies to B:    b'1' <len> <json> once every blob is stored.
Replies to G:    b'1' <8-byte size> <bytes>, or b'0' <len> <json error>.
Replies to K:    b'1' / b'0'.
"""

import hashlib
import hmac
import json
import socket
import time
from typing import Optional

PROTO_VERSION = 2
AUTH_MAX_AGE = 300  # seconds a signed request stays valid
MAX_FRAME_BYTES = 64 * 1024 * 1024  # largest JSON message accepted
CHUNK = 1024 * 1024


class AuthError(Exception):
    """A request wasn't signed with this group's secret, or is stale."""


class ProtocolError(Exception):
    """The other side sent something unexpected."""


class ErrorCode:
    """Why a job didn't finish normally. The supervisor decides what to retry from these."""

    AUTH = "auth"
    VERSION = "version"
    BUSY = "busy"
    DRAINING = "draining"
    BAD_REQUEST = "bad_request"
    UNSUPPORTED = "unsupported"
    MISSING_BLOBS = "missing_blobs"
    DISK_FULL = "disk_full"
    BUILD_FAILED = "build_failed"
    TIMEOUT = "timeout"
    PREEMPTED = "preempted"
    KILLED = "killed"
    OOM = "oom"
    NOT_FOUND = "not_found"
    INTERNAL = "internal"


def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _mac(secret: str, ts: float, body: dict) -> str:
    msg = repr(ts).encode() + b":" + _canonical(body)
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def sign(body: dict, secret: str) -> bytes:
    """Envelope covering the whole body, so nothing in it can be altered."""
    ts = time.time()
    return json.dumps({"v": PROTO_VERSION, "ts": ts, "body": body, "hmac": _mac(secret, ts, body)}).encode()


def verify(data: bytes, secret: str, max_age: float = AUTH_MAX_AGE) -> dict:
    """Return the body of a signed envelope, or raise AuthError."""
    try:
        env = json.loads(data.decode())
    except (ValueError, UnicodeDecodeError):
        raise AuthError("malformed request")
    if not isinstance(env, dict) or "body" not in env:
        raise AuthError("request from an older homie version; both sides need the same version")
    try:
        ts = float(env["ts"])
        body = env["body"]
        given = str(env["hmac"])
    except (KeyError, TypeError, ValueError):
        raise AuthError("malformed request")
    if not isinstance(body, dict):
        raise AuthError("malformed request")
    if not hmac.compare_digest(_mac(secret, ts, body), given):
        raise AuthError("authentication failed (different group secret?)")
    if abs(time.time() - ts) > max_age:
        raise AuthError("request too old (are the two machines' clocks far apart?)")
    return body


# ----------------------------------------------------------------------
# Framing
# ----------------------------------------------------------------------

def send_frame(sock: socket.socket, kind: bytes, payload: bytes) -> None:
    sock.sendall(kind + len(payload).to_bytes(4, "big") + payload)


def send_json(sock: socket.socket, kind: bytes, obj) -> None:
    send_frame(sock, kind, json.dumps(obj).encode())


def recv_exactly(sock: socket.socket, n: int) -> Optional[bytes]:
    """Receive exactly n bytes, or None if the connection closed first."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), CHUNK))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket, max_len: int = MAX_FRAME_BYTES) -> Optional[bytes]:
    """Read a 4-byte length and that many bytes (the type byte is already read)."""
    head = recv_exactly(sock, 4)
    if head is None:
        return None
    length = int.from_bytes(head, "big")
    if length > max_len:
        raise ProtocolError(f"message too large ({length // (1024 * 1024)} MB)")
    return recv_exactly(sock, length)


def recv_reply(sock: socket.socket) -> tuple[bool, dict]:
    """Read a b'1'/b'0' reply followed by a JSON frame."""
    status = recv_exactly(sock, 1)
    if status not in (b"1", b"0"):
        raise ProtocolError("connection closed" if status is None else "unexpected reply")
    data = recv_frame(sock)
    if data is None:
        raise ProtocolError("connection closed")
    return status == b"1", json.loads(data.decode())


def send_reply(sock: socket.socket, ok: bool, obj: dict) -> None:
    send_frame(sock, b"1" if ok else b"0", json.dumps(obj).encode())


def sha256_file(path, chunk: int = CHUNK) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def is_hash(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
