"""Turn a local project (and optional data folder) into a file manifest.

A manifest maps each relative path to (sha256, size). The project is the
folder holding the script, or the nearest parent that looks like a project
root, minus anything .gitignore / .homieignore excludes.
"""

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pathspec

from .config import homie_dir
from .protocol import sha256_file

# Never shipped, whatever the ignore files say
SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "node_modules",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints", ".homie",
    ".idea", ".vscode", ".tox",
}
SKIP_FILES = {".DS_Store"}
ROOT_MARKERS = (".git", "pyproject.toml", "requirements.txt", ".homieignore", "setup.py")
BIG_PROJECT_BYTES = 500 * 1024 * 1024

Manifest = dict[str, tuple[str, int]]  # relpath -> (sha256, size)


@dataclass
class Bundle:
    root: Path
    files: Manifest = field(default_factory=dict)
    sources: dict[str, Path] = field(default_factory=dict)  # relpath -> local file

    @property
    def total_bytes(self) -> int:
        return sum(size for _, size in self.files.values())

    def manifest_id(self) -> str:
        return manifest_id(self.files)


def manifest_id(files: Manifest) -> str:
    """Stable id of a set of files (used to name a dataset on peers)."""
    return hashes_id({p: h for p, (h, _) in files.items()})


def hashes_id(files: dict[str, str]) -> str:
    """manifest_id for a relpath -> sha256 mapping."""
    canon = json.dumps(sorted(files.items()), separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def find_project_root(script: Path) -> Path:
    """Nearest folder at or above the script that looks like a project root.

    Stops at the home folder and filesystem root; falls back to the script's folder.
    """
    script_dir = script.resolve().parent
    home = Path.home().resolve()
    d = script_dir
    while True:
        if any((d / m).exists() for m in ROOT_MARKERS):
            return d
        if d == home or d.parent == d:
            return script_dir
        d = d.parent


class _HashCache:
    """Remembers file hashes by (path, size, mtime) so unchanged files aren't re-read."""

    def __init__(self):
        path = homie_dir() / "hashcache.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), timeout=10)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS h (path TEXT PRIMARY KEY, size INT, mtime INT, sha TEXT)"
        )
        self._lock = threading.Lock()

    def get(self, path: Path, st: os.stat_result) -> str:
        key = str(path)
        with self._lock:
            row = self._db.execute("SELECT size, mtime, sha FROM h WHERE path=?", (key,)).fetchone()
        if row and row[0] == st.st_size and row[1] == st.st_mtime_ns:
            return row[2]
        sha = sha256_file(path)
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO h VALUES (?,?,?,?)", (key, st.st_size, st.st_mtime_ns, sha)
            )
        return sha

    def close(self) -> None:
        with self._lock:
            self._db.commit()
            self._db.close()


def _load_ignore(dirpath: Path) -> Optional[pathspec.PathSpec]:
    lines = []
    for name in (".gitignore", ".homieignore"):
        f = dirpath / name
        if f.is_file():
            try:
                lines += f.read_text(errors="replace").splitlines()
            except OSError:
                pass
    return pathspec.GitIgnoreSpec.from_lines(lines) if lines else None


def scan(root: Path, use_ignore: bool = True, exclude: list[Path] = ()) -> Bundle:
    """Hash every file under root that should be shipped."""
    root = root.resolve()
    excluded = {p.resolve() for p in exclude}
    bundle = Bundle(root=root)
    cache = _HashCache()
    # (folder relative to root, its ignore spec); nested .gitignore files apply below their folder
    specs: list[tuple[str, pathspec.PathSpec]] = []

    def ignored(rel: str, is_dir: bool) -> bool:
        for base, spec in specs:
            if base and not (rel == base or rel.startswith(base + "/")):
                continue
            sub = rel[len(base) + 1:] if base else rel
            if spec.match_file(sub + "/" if is_dir else sub):
                return True
        return False

    try:
        for dirpath, dirnames, filenames in os.walk(root):
            d = Path(dirpath)
            rel_dir = "" if d == root else d.relative_to(root).as_posix()
            if use_ignore:
                spec = _load_ignore(d)
                if spec:
                    specs.append((rel_dir, spec))
            keep = []
            for name in sorted(dirnames):
                full = d / name
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if name in SKIP_DIRS or full.resolve() in excluded or full.is_symlink():
                    continue
                if use_ignore and ignored(rel, True):
                    continue
                keep.append(name)
            dirnames[:] = keep
            for name in sorted(filenames):
                if name in SKIP_FILES:
                    continue
                full = d / name
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if use_ignore and ignored(rel, False):
                    continue
                try:
                    st = full.stat()  # follows symlinks: ship the target's content
                except OSError:
                    continue
                if not full.is_file():
                    continue
                bundle.files[rel] = (cache.get(full, st), st.st_size)
                bundle.sources[rel] = full
    finally:
        cache.close()
    return bundle


def add_file(bundle: Bundle, path: Path, rel: str) -> None:
    """Add one more file (e.g. given with -f from outside the project)."""
    cache = _HashCache()
    try:
        st = path.stat()
        bundle.files[rel] = (cache.get(path, st), st.st_size)
        bundle.sources[rel] = path
    finally:
        cache.close()


def read_requirements(root: Path) -> Optional[str]:
    """The project's pip requirements: requirements.txt, else pyproject dependencies."""
    req = root / "requirements.txt"
    if req.is_file():
        lines = []
        for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.split("#", 1)[0].strip()
            if s:
                lines.append(s)
        return "\n".join(lines) + "\n" if lines else None
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib
        except ImportError:  # Python 3.10
            import tomli as tomllib
        try:
            deps = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {}).get("dependencies") or []
        except Exception:
            return None
        deps = [d.strip() for d in deps if isinstance(d, str) and d.strip()]
        return "\n".join(deps) + "\n" if deps else None
    return None


def local_requirement_lines(requirements: str) -> list[str]:
    """Lines pip would resolve against the local disk; those can't be installed on a peer."""
    bad = []
    for line in requirements.splitlines():
        s = line.strip()
        if s.startswith(("-e", "--editable", "-r", "--requirement", "-c", "--constraint", ".", "/", "file:")):
            bad.append(s)
    return bad


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
