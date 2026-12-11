"""Fast tests: no Docker, no network."""

import json
import time
from pathlib import Path

import pytest

from homie.blobs import BlobStore
from homie.bundle import find_project_root, read_requirements, scan
from homie.jobs import Job, JobResult, safe_relpath
from homie.protocol import AuthError, sign, verify
from homie.scheduler import Peer, Requirements, choose, runtime_for, why_none

H = "a" * 64


# ---- protocol ----------------------------------------------------------------

def test_signed_envelope_roundtrip_and_tamper():
    data = sign({"x": 1, "files": {"a.py": H}}, "s3cret")
    assert verify(data, "s3cret") == {"x": 1, "files": {"a.py": H}}
    with pytest.raises(AuthError):
        verify(data, "other")
    env = json.loads(data)
    env["body"]["files"]["a.py"] = "b" * 64  # swap a file
    with pytest.raises(AuthError):
        verify(json.dumps(env).encode(), "s3cret")


def test_stale_request_rejected():
    data = json.loads(sign({"x": 1}, "s"))
    data["ts"] -= 3600
    from homie.protocol import _mac
    data["hmac"] = _mac("s", data["ts"], data["body"])
    with pytest.raises(AuthError, match="too old"):
        verify(json.dumps(data).encode(), "s")


def test_old_client_gets_clear_error():
    with pytest.raises(AuthError, match="older homie"):
        verify(json.dumps({"job": {}, "auth": {}}).encode(), "s")


# ---- paths and jobs -------------------------------------------------------------

@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a/../../x", "", ".", "a\\b"])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(ValueError):
        safe_relpath(bad)


def test_job_validation():
    good = Job(job_id="r1.1", run_id="r1", sender="me", entry="t.py", manifest={"t.py": H}, token="f" * 32).to_dict()
    assert Job.from_dict(good).entry == "t.py"
    for change in (
        {"entry": "other.py"},
        {"manifest": {"../t.py": H}},
        {"manifest": {"t.py": "nothex"}},
        {"runtime": "vm"},
        {"environment": {"lower": "x"}},
        {"job_id": "a/b"},
        {"token": ""},
    ):
        with pytest.raises(ValueError):
            Job.from_dict({**good, **change})


def test_result_roundtrip():
    r = JobResult(job_id="x", exit_code=0, outputs={"a.txt": [H, 3]}, checkpoints={"c.pt": [H, 9]})
    back = JobResult.from_dict(json.loads(json.dumps(r.to_dict())))
    assert back.outputs == {"a.txt": [H, 3]} and back.ok


# ---- blob store -----------------------------------------------------------------

def test_blob_store_verifies_and_prunes(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    f = tmp_path / "f.bin"
    f.write_bytes(b"x" * 1000)
    h, size = store.put_file(f)
    assert store.has(h) and size == 1000
    assert store.missing([h, "b" * 64]) == ["b" * 64]

    data = b"hello"
    import hashlib
    good = hashlib.sha256(data).hexdigest()
    chunks = iter([data])
    assert store.put_stream(good, 5, lambda n: next(chunks))
    chunks = iter([b"HELLO"])
    assert not store.put_stream("c" * 64, 5, lambda n: next(chunks))  # wrong hash: refused

    # Oldest goes first, kept ones stay
    old = store.path(h)
    import os
    os.utime(old, (time.time() - 1000, time.time() - 1000))
    store.prune(max_bytes=10, keep={good})
    assert not store.has(h) and store.has(good)


def test_copy_out_is_independent_of_store(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    f = tmp_path / "f"
    f.write_text("orig")
    h, _ = store.put_file(f)
    dest = tmp_path / "w" / "f"
    store.copy_out(h, dest)
    dest.write_text("changed")  # a job editing its copy
    assert store.path(h).read_text() == "orig"


# ---- bundling -------------------------------------------------------------------

def test_scan_respects_ignores(tmp_path):
    root = tmp_path / "p"
    (root / "src").mkdir(parents=True)
    (root / "ignored").mkdir()
    (root / ".git").mkdir()
    (root / "src" / "sub").mkdir()
    (root / "train.py").write_text("x")
    (root / "src" / "m.py").write_text("y")
    (root / "src" / "sub" / "skip.bin").write_text("z")
    (root / "src" / ".gitignore").write_text("sub/\n")
    (root / "ignored" / "big.bin").write_text("z")
    (root / "run.log").write_text("z")
    (root / ".git" / "HEAD").write_text("z")
    (root / ".gitignore").write_text("ignored/\n*.log\n")
    (root / ".homieignore").write_text("notes.txt\n")
    (root / "notes.txt").write_text("z")
    files = set(scan(root).files)
    assert files == {"train.py", "src/m.py", ".gitignore", ".homieignore", "src/.gitignore"}


def test_project_root_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    proj = tmp_path / "proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "pyproject.toml").write_text("[project]\nname='x'\ndependencies=['numpy>=1', 'six']\n")
    script = proj / "scripts" / "t.py"
    script.write_text("")
    assert find_project_root(script) == proj
    assert read_requirements(proj) == "numpy>=1\nsix\n"
    (proj / "requirements.txt").write_text("torch==2.3  # comment\n\n# only comment\nnumpy\n")
    assert read_requirements(proj) == "torch==2.3\nnumpy\n"
    lone = tmp_path / "lone"
    lone.mkdir()
    (lone / "x.py").write_text("")
    assert find_project_root(lone / "x.py") == lone


# ---- scheduling -----------------------------------------------------------------

def peer(name, **kw):
    base = dict(name=name, ip="1.1.1.1", port=1, proto=2, docker=True, builds=True,
                cpu_count=8, cpu_limit=4, ram_free_gb=16)
    base.update(kw)
    return Peer(**base)


def test_gpu_jobs_need_passthrough_and_memory():
    a = peer("a", gpu_name="RTX 3090", gpu_passthrough=True, gpu_memory_free_gb=20, accelerator="cuda")
    b = peer("b", gpu_name="RTX 4090", gpu_passthrough=False, gpu_memory_free_gb=24, accelerator="cuda")  # no toolkit
    c = peer("c", gpu_name="Apple M3", accelerator="mps", native=True, docker=False, ram_free_gb=30)
    assert choose([a, b, c], Requirements(gpu=True))[0].name == "a"
    assert choose([a, b, c], Requirements(gpu=True, gpu_mem_gb=22)) is None
    assert choose([a, b, c], Requirements(gpu=True, gpu_type="mps")) == (c, "native")
    assert choose([b, c], Requirements(gpu=True, gpu_type="any"))[0].name == "c"
    assert "no usable" in why_none([b], Requirements(gpu=True))
    pod = peer("pod", docker=False, native=True, gpu_name="A100", accelerator="cuda", gpu_memory_free_gb=80)
    assert choose([pod], Requirements(gpu=True)) == (pod, "native")  # cloud container without Docker


def test_cpu_jobs_and_filters():
    busy = peer("busy", status="busy")
    old = peer("old", proto=1)
    nonet = peer("nonet")
    net = peer("net", network_jobs=True)
    assert choose([busy, old], Requirements()) is None
    assert choose([nonet, net], Requirements(network=True))[0].name == "net"
    assert choose([nonet, net], Requirements(), avoid={"net", "nonet"}) is None
    assert choose([nonet, net], Requirements(peer="nonet"))[0].name == "nonet"
    native_only = peer("mac", docker=False, native=True)
    assert runtime_for(native_only, Requirements()) == ("native", "")


def test_warm_peers_preferred():
    cold = peer("cold", gpu_name="A100", gpu_passthrough=True, gpu_memory_free_gb=40, accelerator="cuda")
    warm = peer("warm", gpu_name="3090", gpu_passthrough=True, gpu_memory_free_gb=24, accelerator="cuda",
                envs=["e1"], datasets=["d1"])
    req = Requirements(gpu=True, env_ids=["e1"], data_id="d1", needs_build=True)
    assert choose([cold, warm], req)[0].name == "warm"  # 24 + 20 bonus beats 40
    nobuild = peer("nobuild", builds=False)
    assert runtime_for(nobuild, Requirements(needs_build=True, env_ids=["e2"]))[0] is None
    assert runtime_for(peer("nb", builds=False, envs=["e2"]), Requirements(needs_build=True, env_ids=["e2"]))[0] == "docker"
