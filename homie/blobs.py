"""Content-addressed file store.

Every file that crosses the network (code, data, checkpoints, outputs) is
stored once under its SHA-256. Senders ask which hashes a peer is missing and
upload only those, so re-running a project sends almost nothing, and a
dataset is sent to each peer once.
"""

import hashlib
import os
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from .compat import force_unlink
from .protocol import CHUNK, is_hash, sha256_file


class BlobError(Exception):
    pass


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._tmp = self.root / "tmp"
        self._tmp.mkdir(exist_ok=True)
        self._lock = threading.Lock()

    def path(self, h: str) -> Path:
        if not is_hash(h):
            raise BlobError(f"invalid blob hash {h!r}")
        return self.root / h[:2] / h

    def has(self, h: str) -> bool:
        try:
            return self.path(h).is_file()
        except BlobError:
            return False

    def missing(self, hashes: Iterable[str]) -> list[str]:
        return sorted({h for h in hashes if not self.has(h)})

    def size(self, h: str) -> int:
        return self.path(h).stat().st_size

    def touch(self, h: str) -> None:
        try:
            os.utime(self.path(h))
        except OSError:
            pass

    def _commit(self, tmp: Path, h: str) -> None:
        dest = self.path(h)
        dest.parent.mkdir(exist_ok=True)
        os.chmod(tmp, 0o444)  # blobs are shared (hard-linked into datasets): never edited in place
        if dest.exists():
            # Same hash, same bytes; and Windows can't replace a read-only file
            force_unlink(tmp)
            return
        os.replace(tmp, dest)

    def put_stream(self, expected: str, size: int, read: Callable[[int], Optional[bytes]]) -> bool:
        """Store `size` bytes read from `read`; False if they don't hash to `expected`.

        Always consumes exactly `size` bytes so the stream stays in sync.
        Raises BlobError if the stream ends early.
        """
        fd, tmp = tempfile.mkstemp(dir=self._tmp)
        h = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as f:
                left = size
                while left:
                    chunk = read(min(left, CHUNK))
                    if not chunk:
                        raise BlobError("connection closed during upload")
                    h.update(chunk)
                    f.write(chunk)
                    left -= len(chunk)
            if h.hexdigest() != expected:
                return False
            if self.has(expected):
                os.unlink(tmp)
            else:
                self._commit(Path(tmp), expected)
            return True
        finally:
            if os.path.exists(tmp):
                force_unlink(tmp)

    def put_file(self, src, known_hash: Optional[str] = None, root=None) -> tuple[str, int]:
        """Copy a file into the store; returns (hash, size).

        With `root`, src is a path relative to it that is opened without
        following symlinks at any level: for files a job wrote, which must
        never lead outside the job's folders.
        """
        fd, tmp = tempfile.mkstemp(dir=self._tmp)
        os.close(fd)
        try:
            if root is not None:
                with open_beneath(root, str(src)) as f_in, open(tmp, "wb") as f_out:
                    shutil.copyfileobj(f_in, f_out, CHUNK)
            else:
                shutil.copyfile(Path(src), tmp)
            h = sha256_file(tmp)  # hash the copy, in case the source changes meanwhile
            if known_hash and known_hash != h:
                raise BlobError(f"{src} changed while it was being sent")
            size = os.path.getsize(tmp)
            if self.has(h):
                self.touch(h)
            else:
                self._commit(Path(tmp), h)
            return h, size
        finally:
            if os.path.exists(tmp):
                force_unlink(tmp)

    def copy_out(self, h: str, dest, mode: int = 0o644) -> None:
        """Write a blob to dest (a real copy, which may then be edited)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.homie-tmp")
        shutil.copyfile(self.path(h), tmp)
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
        self.touch(h)

    def link_out(self, h: str, dest) -> None:
        """Hard-link a blob to dest (read-only use only), copying across filesystems."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(self.path(h), dest)
        except OSError:
            shutil.copyfile(self.path(h), dest)
            os.chmod(dest, 0o444)
        self.touch(h)

    def total_bytes(self) -> int:
        total = 0
        for sub in self.root.iterdir():
            if sub.is_dir() and sub.name != "tmp":
                for f in sub.iterdir():
                    try:
                        total += f.stat().st_size
                    except OSError:
                        pass
        return total

    def prune(self, max_bytes: int, keep: set[str] = frozenset()) -> int:
        """Delete least recently used blobs until the store fits max_bytes. Returns bytes freed."""
        with self._lock:
            entries = []
            total = 0
            for sub in self.root.iterdir():
                if not sub.is_dir() or sub.name == "tmp":
                    continue
                for f in sub.iterdir():
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    total += st.st_size
                    entries.append((st.st_mtime, st.st_size, f))
            freed = 0
            if total <= max_bytes:
                return 0
            for _, size, f in sorted(entries):
                if total - freed <= max_bytes:
                    break
                if f.name in keep:
                    continue
                try:
                    force_unlink(f)  # blobs are read-only, which Windows won't delete
                    freed += size
                except OSError:
                    pass
            # leftover temp files from interrupted uploads
            cutoff = time.time() - 24 * 3600
            for f in self._tmp.iterdir():
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass
            return freed


def open_beneath(root, rel: str):
    """Open root/rel for reading, refusing symlinks anywhere in rel and non-regular files."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    dflags = flags | getattr(os, "O_DIRECTORY", 0)
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise OSError(f"bad path {rel!r}")
    dirfd = os.open(str(root), dflags)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, dflags, dir_fd=dirfd)
            os.close(dirfd)
            dirfd = nxt
        fd = os.open(parts[-1], flags, dir_fd=dirfd)
    finally:
        os.close(dirfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{rel} is not a regular file")
    return os.fdopen(fd, "rb")
