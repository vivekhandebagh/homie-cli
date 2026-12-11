"""Discovery across networks that don't carry broadcasts (Tailscale, VPNs, the internet).

Every daemon here gets its own discovery port, so LAN broadcasts can't reach
the others: they can only find each other through `homie add`, heartbeat
replies and gossip, which is exactly the situation on Tailscale. The daemons
announce a LAN IP in their heartbeats while their packets really come from
127.0.0.1, so the tests also catch trusting the claimed address.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from conftest import requires_docker
from harness import REPO, free_port

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals in the harness")


class Mesh:
    def __init__(self, root: Path):
        self.root = root
        self.secret = secrets.token_urlsafe(12)
        self.nodes: dict[str, dict] = {}

    def home(self, name: str) -> Path:
        return self.root / name

    def env(self, name: str) -> dict:
        env = dict(os.environ, HOMIE_HOME=str(self.home(name)), PYTHONPATH=str(REPO),
                   PYTHONUNBUFFERED="1", COLUMNS="200")
        env.pop("HOMIE_STATIC_PEERS", None)
        return env

    def configure(self, name: str, add: list[str] = ()) -> dict:
        home = self.home(name)
        home.mkdir(parents=True, exist_ok=True)
        node = {"name": name, "dport": free_port(), "wport": free_port()}
        (home / "config.yaml").write_text(yaml.dump({
            "name": name, "group_secret": self.secret,
            "discovery_port": node["dport"], "worker_port": node["wport"],
            "heartbeat_interval": 0.5, "peer_timeout": 10.0,
        }))
        self.nodes[name] = node
        if add:
            self.add(name, *add)
        return node

    def addr(self, name: str) -> str:
        return f"127.0.0.1:{self.nodes[name]['dport']}"

    def add(self, name: str, *targets: str) -> None:
        r = self.homie(name, "add", *[self.addr(t) for t in targets])
        assert r.returncode == 0, r.stdout + r.stderr

    def start(self, name: str, add: list[str] = ()) -> None:
        self.configure(name, add)
        log = open(self.root / f"{name}.log", "ab")
        self.nodes[name]["proc"] = subprocess.Popen(
            [sys.executable, "-m", "homie.cli", "serve"],
            env=self.env(name), stdout=log, stderr=subprocess.STDOUT,
        )

    def homie(self, name: str, *args: str, timeout: float = 120, cwd=None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "homie.cli", *args], env=self.env(name),
                              capture_output=True, text=True, timeout=timeout, cwd=cwd)

    def seen_by(self, name: str) -> dict[str, str]:
        """Peers in a daemon's cache: name -> ip."""
        try:
            data = json.loads((self.home(name) / "peer_cache.json").read_text())
        except (OSError, ValueError):
            return {}
        return {p["name"]: p["ip"] for p in data.get("peers", [])}

    def wait_seen(self, name: str, expected: set[str], timeout: float = 30) -> dict[str, str]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            seen = self.seen_by(name)
            if expected <= set(seen):
                return seen
            time.sleep(0.3)
        logs = "\n".join(f"--- {n}\n{(self.root / f'{n}.log').read_text()[-1500:]}"
                         for n in self.nodes if (self.root / f"{n}.log").exists())
        raise AssertionError(f"{name} sees {sorted(self.seen_by(name))}, expected {sorted(expected)}\n{logs}")

    def close(self) -> None:
        for n in self.nodes.values():
            p = n.get("proc")
            if p and p.poll() is None:
                p.send_signal(signal.SIGKILL)
                p.wait(timeout=30)


@pytest.fixture
def mesh(tmp_path):
    m = Mesh(tmp_path / "mesh")
    yield m
    m.close()


def test_one_sided_add_and_real_addresses(mesh):
    mesh.start("alice")
    mesh.start("bob", add=["alice"])  # only bob adds alice
    seen_by_alice = mesh.wait_seen("alice", {"bob"})
    seen_by_bob = mesh.wait_seen("bob", {"alice"})
    # Addresses come from the packets (127.0.0.1 here), not the LAN IP heartbeats claim
    assert seen_by_alice["bob"] == "127.0.0.1"
    assert seen_by_bob["alice"] == "127.0.0.1"


def test_group_meshes_through_one_contact(mesh):
    mesh.start("alice")
    mesh.start("bob", add=["alice"])
    mesh.start("carol", add=["alice"])  # carol knows only alice
    mesh.wait_seen("carol", {"alice", "bob"})
    mesh.wait_seen("bob", {"alice", "carol"})
    mesh.wait_seen("alice", {"bob", "carol"})


def test_add_while_running(mesh):
    mesh.start("alice")
    mesh.start("bob")
    time.sleep(2)
    assert "alice" not in mesh.seen_by("bob")
    mesh.add("bob", "alice")  # no restart
    mesh.wait_seen("bob", {"alice"})


def test_one_off_client_reaches_the_mesh(mesh):
    mesh.start("alice")
    mesh.start("bob", add=["alice"])
    mesh.wait_seen("alice", {"bob"})
    mesh.configure("laptop", add=["alice"])  # no daemon, knows only alice
    r = mesh.homie("laptop", "peers", "--wait", "6")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "alice" in r.stdout and "bob" in r.stdout, r.stdout
    time.sleep(1)
    assert "laptop" not in mesh.seen_by("alice")  # clients aren't listed as workers


@requires_docker
def test_run_job_on_peer_found_through_gossip(mesh, tmp_path):
    mesh.start("alice")
    mesh.start("gpu-box", add=["alice"])
    mesh.wait_seen("alice", {"gpu-box"})
    mesh.configure("laptop", add=["alice"])
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "hello.py").write_text("print('hello from', __import__('os').environ.get('HOMIE_JOB_ID'))\n")
    r = mesh.homie("laptop", "run", "--peer", "gpu-box", "hello.py", cwd=proj, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "hello from" in r.stdout


def test_parse_address():
    from homie.discovery import parse_address

    assert parse_address("100.101.102.103", 5555) == ("100.101.102.103", 5555)
    assert parse_address("bobs-pc", 5555) == ("bobs-pc", 5555)
    assert parse_address("bobs-pc.tail1234.ts.net:5600", 5555) == ("bobs-pc.tail1234.ts.net", 5600)
    for bad in ("", "1.2.3", "a b", "host:0", "host:99999", "fd7a:115c::1", "bad/name"):
        with pytest.raises(ValueError):
            parse_address(bad, 5555)
