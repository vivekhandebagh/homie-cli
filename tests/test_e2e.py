"""End-to-end: real `homie serve` workers and runs, on this machine.

Needs Docker. Each test builds a fresh little network (see harness.py).
"""

import re
import time

import pytest

from conftest import requires_docker

pytestmark = requires_docker


def steps(net, rid):
    return [int(s) for s in re.findall(r"step (\d+)", net.output(rid))]


def test_run_streams_output_and_saves_files(net, project):
    net.add_worker("alice")
    (project / "ignored").mkdir()
    (project / "ignored" / "big.bin").write_bytes(b"0" * 1000)
    r = net.homie("run", "hello.py", "one", "--two", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "hello ['one', '--two']" in r.stdout
    assert "ignored-dir-shipped False" in r.stdout  # .gitignore respected
    assert "to stderr" in r.stdout
    assert (project / "out" / "result.txt").read_text() == "one --two"

    # Second run: alice already has every file, nothing is uploaded
    r2 = net.homie("run", "hello.py", cwd=project)
    assert r2.returncode == 0
    assert "already has all" in r2.stdout


def test_script_failure_exit_code_and_retries(net, project):
    net.add_worker("alice")
    r = net.homie("run", "fail.py", "7", cwd=project)
    assert r.returncode == 7
    assert "about to fail" in r.stdout and "Exit code 7" in r.stdout

    rid = net.start_run("--retries", "1", "fail.py", "4", cwd=project)
    st = net.wait_done(rid)
    assert st["status"] == "failed" and st["exit_code"] == 4
    assert [a["outcome"] for a in st["attempts"]] == ["exit 4", "exit 4"]


def test_graceful_preemption_resumes_from_checkpoint(net, project):
    net.add_worker("alice")
    net.add_worker("bob")
    rid = net.start_run("train_ckpt.py", "14", "0.4", cwd=project)
    first = net.wait_for(lambda: net.state(rid).get("status") == "running" and net.state(rid)["peer"], 120, "start", rid)
    net.wait_for(lambda: len(steps(net, rid)) >= 4, 60, "progress", rid)
    net.stop_worker(first, graceful=True)  # like Ctrl+C on 'homie up'

    st = net.wait_done(rid)
    assert st["status"] == "succeeded", st
    peers = [a["peer"] for a in st["attempts"]]
    assert peers[0] == first and peers[-1] != first
    assert st["attempts"][0]["outcome"] == "preempted"
    resumed = re.search(r"resumed from step (\d+)", net.output(rid))
    assert resumed and 4 <= int(resumed.group(1)) < 14  # continued, didn't restart
    assert (project / "final.txt").read_text() == "14"
    # Local copy of the checkpoint folder is current
    from harness import Net  # noqa
    ckpt = net.sender_home / "runs" / rid / "checkpoints" / "state.json"
    assert '"step": 14' in ckpt.read_text()


def test_hard_crash_detected_and_resumed(net, project):
    net.add_worker("alice")
    net.add_worker("bob")
    rid = net.start_run("--lost-after", "8", "train_ckpt.py", "40", "0.3", cwd=project)
    first = net.wait_for(lambda: net.state(rid).get("status") == "running" and net.state(rid)["peer"], 120, "start", rid)
    ckpt = net.sender_home / "runs" / rid / "checkpoints" / "state.json"

    def saved_step():
        try:
            return int(re.search(r"(\d+)", ckpt.read_text()).group(1))
        except (OSError, AttributeError):
            return 0

    net.wait_for(lambda: saved_step() >= 4, 60, "a checkpoint to reach the sender", rid)
    have = saved_step()
    net.stop_worker(first, graceful=False)  # power cut: no goodbye
    t = time.time()

    st = net.wait_done(rid, 300)
    assert st["status"] == "succeeded", st
    assert st["attempts"][0]["outcome"] == "lost"
    resumed = re.search(r"resumed from step (\d+)", net.output(rid))
    assert resumed and int(resumed.group(1)) >= have
    assert time.time() - t < 120


def test_kill_stops_the_job(net, project):
    net.add_worker("alice")
    rid = net.start_run("sleep.py", "600", cwd=project)
    net.wait_for(lambda: "tick 2" in net.output(rid), 120, "ticks", rid)
    r = net.homie("kill", rid, cwd=project)
    assert "Killed run" in r.stdout, r.stdout
    st = net.wait_done(rid, 60)
    assert st["status"] == "killed"
    # The worker is free again
    r2 = net.homie("run", "hello.py", cwd=project)
    assert r2.returncode == 0


def test_queue_waits_for_a_free_peer(net, project):
    net.add_worker("alice", max_concurrent_jobs=1)
    a = net.start_run("sleep.py", "6", cwd=project)
    net.wait_for(lambda: net.state(a).get("status") == "running", 120, "first run", a)
    b = net.start_run("hello.py", "second", cwd=project)
    net.wait_for(lambda: any(e["k"] == "wait" for e in net.events(b)), 60, "second run to queue", b)
    assert net.wait_done(b, 120)["status"] == "succeeded"
    assert net.state(a)["finished"] <= net.state(b)["finished"]


def test_data_is_mounted_read_only_and_cached(net, project, tmp_path):
    net.add_worker("alice")
    data = tmp_path / "dataset"
    (data / "sub").mkdir(parents=True)
    (data / "a.bin").write_bytes(b"x" * 5000)
    (data / "sub" / "b.bin").write_bytes(b"y" * 3000)
    r = net.homie("run", "--data", str(data), "read_data.py", cwd=project)
    assert r.returncode == 0, r.stdout
    assert "data files ['a.bin', 'sub'] bytes 8000" in r.stdout
    assert "data writable: no" in r.stdout
    r2 = net.homie("run", "--data", str(data), "read_data.py", cwd=project)
    assert "already has all" in r2.stdout


def test_requirements_build_once(net, project):
    import docker
    from homie.envs import docker_image_tag, env_id
    net.add_worker("alice")
    (project / "requirements.txt").write_text("six==1.16.0\n")
    try:  # Docker images outlive test networks; start cold
        docker.from_env().images.remove(docker_image_tag(env_id("docker", "python:3.11-slim", "six==1.16.0\n")), force=True)
    except docker.errors.ImageNotFound:
        pass
    r = net.homie("run", "uses_dep.py", cwd=project, timeout=600)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "six version 1.16.0" in r.stdout
    assert "Building environment" in r.stdout
    r2 = net.homie("run", "uses_dep.py", cwd=project)
    assert r2.returncode == 0 and "Building environment" not in r2.stdout


def test_map_shards(net, project):
    net.add_worker("alice", max_concurrent_jobs=2)
    net.add_worker("bob", max_concurrent_jobs=2)
    r = net.homie("map", "--shards", "4", "hello.py", cwd=project, timeout=300)
    assert r.returncode == 0, r.stdout
    for i in range(4):
        assert f"shard {i} 4" in r.stdout
    assert r.stdout.count("Done") == 4


def test_native_runtime(net, project):
    net.add_worker("mac", env={"HOMIE_DISABLE_DOCKER": "1"}, allow_native_runs=True)
    rid = net.start_run("train_ckpt.py", "3", "0.1", cwd=project)
    st = net.wait_done(rid, 180)
    assert st["status"] == "succeeded", net.events(rid)
    assert "(native)" in " ".join(e["d"] for e in net.events(rid) if e["k"] == "start")


def test_refuses_native_unless_allowed(net, project):
    net.add_worker("mac", env={"HOMIE_DISABLE_DOCKER": "1"})
    rid = net.start_run("--queue-timeout", "6", "hello.py", cwd=project)
    st = net.wait_done(rid, 60)
    assert st["status"] == "failed" and "No suitable peer" in st["error"]


def test_untrusted_outputs_are_contained(net, project):
    net.add_worker("alice")
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("[core]\n")
    original = (project / "hello.py").read_text()
    rid = net.start_run("sneaky.py", cwd=project)
    st = net.wait_done(rid, 120)
    assert st["status"] == "succeeded", net.events(rid)
    assert (project / "legit.txt").read_text() == "legit"
    assert not list(project.glob("loot_*"))  # symlinks to host files never come back
    assert (project / ".git" / "config").read_text() == "[core]\n"  # .git untouched
    assert (project / "hello.py").read_text() == original  # sources not overwritten...
    assert "modified by the job" in (project / f"hello.py.from-{rid}").read_text()  # ...saved beside them
    ckpts = net.sender_home / "runs" / rid / "checkpoints"
    assert (ckpts / "real.txt").exists() and not (ckpts / "ckpt_link").exists()


def test_jobs_need_their_token(net, project):
    """Another group member can't follow, fetch from, or kill your job by claiming your name."""
    from homie.client import Client
    from homie.config import HomieConfig
    from homie.scheduler import Peer

    w = net.add_worker("alice")
    rid = net.start_run("sleep.py", "60", cwd=project)
    net.wait_for(lambda: "tick 1" in net.output(rid), 120, "ticks", rid)
    st = net.state(rid)
    peer = Peer(name="alice", ip="127.0.0.1", port=w["port"])
    mallory = Client(HomieConfig(name="sender", group_secret=net.secret))  # same name, no token
    assert not mallory.kill_job(peer, st["job_id"], "0" * 32)
    sock = mallory.attach(peer, st["job_id"], "0" * 32, 0)
    kind, result = next(mallory.events(sock, [0]))
    assert kind == "result" and result.error_code == "not_found"
    assert net.state(rid)["status"] == "running"
    net.homie("kill", rid, cwd=project)


def test_env_id_must_match_requirements(net, project):
    """A job can't plant different packages under an environment id others reuse."""
    import secrets
    from homie.client import Client
    from homie.config import HomieConfig
    from homie.envs import env_id
    from homie.jobs import Job
    from homie.scheduler import Peer

    w = net.add_worker("alice")
    client = Client(HomieConfig(name="eve", group_secret=net.secret))
    peer = Peer(name="alice", ip="127.0.0.1", port=w["port"])
    import hashlib
    code = b"print(1)\n"
    h = hashlib.sha256(code).hexdigest()
    p = project / "x.py"
    p.write_bytes(code)
    client.upload(peer, [(h, len(code), str(p))])
    job = Job(job_id="evil.1", run_id="evil", sender="eve", entry="x.py", manifest={"x.py": h},
              requirements="evil-package\n", env_id=env_id("docker", "python:3.11-slim", "six\n"),
              token=secrets.token_hex(16))
    sock = client.submit(peer, job)
    result = [d for k, d in client.events(sock, [0]) if k == "result"][0]
    assert result.error_code == "bad_request" and "environment id" in result.error
