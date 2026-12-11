"""Cross-platform behaviour: paths, cleanup, process control, Docker discovery, doctor.

These run on macOS, Linux and Windows without Docker.
"""

import ntpath
import os
import stat
import subprocess
import sys
import time

import pytest

from homie import compat, jobs


# ----------------------------------------------------------------------
# Paths from the network
# ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "a/../../x", "", ".", "a\\b", "x\x00y"])
def test_safe_relpath_rejects_escapes_everywhere(name):
    with pytest.raises(ValueError):
        jobs.safe_relpath(name)


@pytest.mark.parametrize("name", ["src/a.py", "out/model.pt", "a/./b.txt"])
def test_safe_relpath_accepts_normal_paths(name):
    assert jobs.safe_relpath(name) == name.replace("/./", "/")


@pytest.fixture
def windows_paths(monkeypatch):
    """Make safe_relpath apply Windows path rules, whatever OS runs the test."""
    monkeypatch.setattr(jobs, "IS_WINDOWS", True)
    monkeypatch.setattr(jobs.os, "path", ntpath)
    monkeypatch.setattr(jobs.os, "sep", "\\")


@pytest.mark.parametrize("name", [
    "D:evil.txt",        # another drive
    "C:x",               # drive-relative
    "a/b:stream",        # alternate data stream
    "nul", "NUL.txt", "out/con.log", "COM1", "lpt9.dat",  # devices
    "a.", "dir /x",      # trailing dot/space get stripped by Windows
])
def test_safe_relpath_windows_hazards(windows_paths, name):
    with pytest.raises(ValueError):
        jobs.safe_relpath(name)


@pytest.mark.parametrize("name", ["src/a.py", "console.txt", "nully.py", "a.b.c"])
def test_safe_relpath_windows_allows_normal(windows_paths, name):
    assert jobs.safe_relpath(name) == name


def test_colons_still_fine_off_windows():
    if compat.IS_WINDOWS:
        pytest.skip("POSIX-only behaviour")
    assert jobs.safe_relpath("ckpt-12:30.pt") == "ckpt-12:30.pt"


# ----------------------------------------------------------------------
# Deleting read-only things
# ----------------------------------------------------------------------

def _make_readonly_tree(root):
    (root / "sub").mkdir(parents=True)
    for p in (root / "a.txt", root / "sub" / "b.txt"):
        p.write_text("x")
        os.chmod(p, 0o444)
    os.chmod(root / "sub", 0o555)  # read-only folder: POSIX can't delete inside it


def test_rmtree_removes_readonly_files_and_folders(tmp_path):
    root = tmp_path / "tree"
    _make_readonly_tree(root)
    compat.rmtree(root)
    assert not root.exists()


def test_rmtree_missing_is_fine(tmp_path):
    compat.rmtree(tmp_path / "nope")


def test_force_unlink_readonly(tmp_path):
    f = tmp_path / "blob"
    f.write_text("x")
    os.chmod(f, 0o444)
    compat.force_unlink(f)
    assert not f.exists()
    compat.force_unlink(f)  # already gone: no error


def _put(store, tmp_path, data: bytes) -> str:
    src = tmp_path / f"src-{len(list(tmp_path.iterdir()))}"
    src.write_bytes(data)
    return store.put_file(src)[0]


def test_blob_store_prunes_readonly_blobs(tmp_path):
    from homie.blobs import BlobStore

    store = BlobStore(tmp_path / "blobs")
    hashes = [_put(store, tmp_path, bytes([i]) * 1000) for i in range(3)]
    for h in hashes:
        assert store.has(h)
        assert not (store.path(h).stat().st_mode & stat.S_IWUSR)  # stored read-only
    freed = store.prune(max_bytes=1000)
    assert freed == 2000
    assert sum(store.has(h) for h in hashes) == 1


def test_blob_commit_over_existing_readonly_blob(tmp_path):
    """Two uploads of the same blob racing: the second commit must not fail (Windows)."""
    import hashlib
    from homie.blobs import BlobStore

    store = BlobStore(tmp_path / "blobs")
    h = hashlib.sha256(b"same").hexdigest()
    for _ in range(2):
        tmp = tmp_path / "upload.tmp"
        tmp.write_bytes(b"same")
        store._commit(tmp, h)
        assert not tmp.exists()
    assert store.path(h).read_bytes() == b"same"


# ----------------------------------------------------------------------
# Stopping processes and their children
# ----------------------------------------------------------------------

CHILD_TREE = r"""
import subprocess, sys, time, signal
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
time.sleep(60)
"""


def _alive(pid: int) -> bool:
    import psutil
    try:
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_dead(pid: int, timeout: float = 10) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def _start_tree():
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD_TREE], stdout=subprocess.PIPE, text=True, **compat.new_group_kwargs()
    )
    child_pid = int(proc.stdout.readline())
    return proc, child_pid


def test_kill_tree_kills_children():
    proc, child = _start_tree()
    compat.kill_tree(proc)
    proc.wait(timeout=10)
    assert _wait_dead(child), "grandchild survived kill_tree"


def test_ask_to_stop_then_kill():
    proc, child = _start_tree()
    compat.ask_to_stop(proc)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        compat.kill_tree(proc)
        proc.wait(timeout=10)
    compat.kill_tree(proc)  # already exited: must not raise
    # the polite signal may leave the grandchild running; clean it up
    if _alive(child):
        import psutil
        psutil.Process(child).kill()


def test_native_executor_stop_and_timeout(tmp_path):
    from homie.native import NativeExecutor

    ex = NativeExecutor()
    out = []
    start = time.time()
    result = ex.run(
        job_id="t1",
        command=[sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(60)"],
        cwd=str(tmp_path), environment={}, home=str(tmp_path),
        on_output=lambda stream, text: out.append(text), timeout=2,
    )
    assert result.timed_out and time.time() - start < 20
    assert "hi" in "".join(out)


# ----------------------------------------------------------------------
# Finding Docker, usernames, doctor
# ----------------------------------------------------------------------

def test_default_username():
    assert compat.default_username()


def test_docker_endpoints_never_raise():
    eps = compat.docker_endpoints()
    assert isinstance(eps, list)
    assert len(eps) == len(set(eps))


def test_connect_docker_falls_back(monkeypatch):
    import docker

    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def broken():
        raise docker.errors.DockerException("default endpoint missing")

    monkeypatch.setattr(docker, "from_env", broken)
    tried = []

    class FakeClient:
        def __init__(self, base_url):
            tried.append(base_url)
            if base_url != "unix:///good.sock":
                raise docker.errors.DockerException("nope")

        def ping(self):
            return True

    monkeypatch.setattr(docker, "DockerClient", FakeClient)
    monkeypatch.setattr(compat, "docker_endpoints", lambda: ["unix:///bad.sock", "unix:///good.sock"])
    client = compat.connect_docker()
    assert tried == ["unix:///bad.sock", "unix:///good.sock"]
    assert compat.docker_endpoint_of(client) == "unix:///good.sock"


def test_connect_docker_respects_docker_host(monkeypatch):
    import docker

    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    monkeypatch.setattr(docker, "from_env", lambda: (_ for _ in ()).throw(docker.errors.DockerException("down")))
    monkeypatch.setattr(compat, "docker_endpoints", lambda: pytest.fail("must not look elsewhere"))
    with pytest.raises(docker.errors.DockerException):
        compat.connect_docker()


def test_doctor_runs_without_crashing():
    from homie.doctor import FAIL, INFO, OK, WARN, run_checks

    checks = run_checks()
    titles = [c.title for c in checks]
    assert "Python" in titles and "Docker" in titles
    assert all(c.status in (OK, WARN, FAIL, INFO) for c in checks)


def test_setup_noninteractive_keeps_settings(homie_home):
    from click.testing import CliRunner
    from homie.cli import cli
    from homie.config import load_config, save_config

    runner = CliRunner()
    r = runner.invoke(cli, ["setup", "--name", "alice", "--secret", "s1", "--yes"])
    assert r.exit_code == 0, r.output
    cfg = load_config()
    assert (cfg.name, cfg.group_secret) == ("alice", "s1")

    cfg.container_cpu_limit = 7.0
    save_config(cfg)
    r = runner.invoke(cli, ["setup", "--yes"])  # re-run: keep everything
    assert r.exit_code == 0, r.output
    cfg = load_config()
    assert (cfg.name, cfg.group_secret, cfg.container_cpu_limit) == ("alice", "s1", 7.0)


def test_config_file_is_utf8(homie_home):
    from homie.config import HomieConfig, load_config, save_config

    save_config(HomieConfig(name="Zoë 🏠"))
    assert load_config().name == "Zoë 🏠"


@pytest.mark.parametrize("encoding", ["cp1252", "cp1252:surrogateescape", "ascii:strict"])
def test_cli_survives_non_utf8_output(homie_home, encoding):
    """Windows pipes are cp1252: printing emoji used to crash setup before it saved."""
    env = dict(os.environ, PYTHONIOENCODING=encoding, HOMIE_HOME=str(homie_home))
    r = subprocess.run(
        [sys.executable, "-m", "homie.cli", "setup", "--name", "x", "--secret", "y", "--yes"],
        capture_output=True, env=env, timeout=120,
    )
    assert r.returncode == 0, r.stderr.decode("cp1252", "replace")
    assert (homie_home / "config.yaml").exists()
