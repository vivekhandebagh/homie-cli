"""A small homie network on one machine: real worker processes, one sender.

Each peer gets its own HOMIE_HOME and port; the sender finds them through
HOMIE_STATIC_PEERS instead of UDP broadcast. Used by the end-to-end tests,
and by the cloud test suite with remote addresses instead of localhost.
"""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import yaml

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Net:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.secret = secrets.token_urlsafe(16)
        self.workers: dict[str, dict] = {}
        self.peers_file = self.root / "peers.json"
        self.sender_home = self.root / "sender"
        self._write_config(self.sender_home, "sender", free_port())
        self._write_peers()

    # ------------------------------------------------------------------

    def _write_config(self, home: Path, name: str, port: int, **extra) -> None:
        home.mkdir(parents=True, exist_ok=True)
        cfg = {
            "name": name,
            "worker_port": port,
            "discovery_port": free_port(),
            "group_secret": self.secret,
            "container_timeout": 600,
            "checkpoint_poll_seconds": 1.0,
            "preempt_grace_seconds": 10,
            "result_retention": 600,
        }
        cfg.update(extra)
        (home / "config.yaml").write_text(yaml.dump(cfg))

    def _write_peers(self) -> None:
        peers = [{"name": n, "ip": "127.0.0.1", "port": w["port"]} for n, w in self.workers.items()]
        self.peers_file.write_text(json.dumps(peers))

    def env(self, home: Path, **extra) -> dict:
        env = dict(os.environ)
        env.update({
            "HOMIE_HOME": str(home),
            "HOMIE_STATIC_PEERS": str(self.peers_file),
            "PYTHONPATH": str(REPO),
            "PYTHONUNBUFFERED": "1",
        })
        env.update(extra)
        return env

    # ------------------------------------------------------------------

    def add_worker(self, name: str, env: Optional[dict] = None, **config) -> dict:
        port = free_port()
        home = self.root / name
        self._write_config(home, name, port, **config)
        log = open(self.root / f"{name}.log", "ab")
        proc = subprocess.Popen(
            [sys.executable, "-m", "homie.cli", "serve", "--no-discovery"],
            env=self.env(home, **(env or {})), stdout=log, stderr=subprocess.STDOUT,
        )
        w = {"name": name, "port": port, "home": home, "proc": proc, "env": env or {}, "config": config}
        self.workers[name] = w
        self._write_peers()
        self._wait_listening(port, proc, name)
        return w

    def _wait_listening(self, port: int, proc, name: str, timeout: float = 60) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"worker {name} exited:\n{self.worker_log(name)}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError(f"worker {name} didn't start:\n{self.worker_log(name)}")

    def worker_log(self, name: str) -> str:
        try:
            return (self.root / f"{name}.log").read_text()
        except OSError:
            return ""

    def stop_worker(self, name: str, graceful: bool = True, wait: bool = True) -> None:
        w = self.workers[name]
        w["proc"].send_signal(signal.SIGTERM if graceful else signal.SIGKILL)
        if wait:
            w["proc"].wait(timeout=180)

    def restart_worker(self, name: str) -> None:
        w = self.workers.pop(name)
        if w["proc"].poll() is None:
            self.stop_worker_proc(w)
        self.add_worker(name, env=w["env"], **w["config"])

    @staticmethod
    def stop_worker_proc(w) -> None:
        w["proc"].send_signal(signal.SIGKILL)
        w["proc"].wait(timeout=30)

    def close(self) -> None:
        for w in self.workers.values():
            if w["proc"].poll() is None:
                w["proc"].send_signal(signal.SIGKILL)
                try:
                    w["proc"].wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
        # supervisors started by the sender
        runs = self.sender_home / "runs"
        if runs.exists():
            for st in runs.glob("*/state.json"):
                try:
                    pid = json.loads(st.read_text()).get("pid")
                    if pid:
                        os.kill(pid, signal.SIGKILL)
                except (OSError, ValueError):
                    pass
        try:
            import docker
            client = docker.from_env()
            for name in self.workers:
                for c in client.containers.list(all=True, filters={"label": f"homie.worker={name}"}):
                    c.remove(force=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Acting as the sender
    # ------------------------------------------------------------------

    def homie(self, *args: str, cwd: Path, timeout: float = 600, check: bool = False) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, "-m", "homie.cli", *args],
            cwd=str(cwd), env=self.env(self.sender_home, COLUMNS="200"),
            capture_output=True, text=True, timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"homie {' '.join(args)} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        return proc

    def start_run(self, *args: str, cwd: Path) -> str:
        """`homie run --detach ...`; returns the run id."""
        out = self.homie("run", "--detach", *args, cwd=cwd, check=True).stdout
        for line in out.splitlines():
            if line.startswith("Run "):
                return line.split()[1]
        raise AssertionError(f"no run id in output:\n{out}")

    def state(self, run_id: str) -> dict:
        try:
            return json.loads((self.sender_home / "runs" / run_id / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def events(self, run_id: str) -> list[dict]:
        path = self.sender_home / "runs" / run_id / "events.jsonl"
        if not path.exists():
            return []
        out = []
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def output(self, run_id: str) -> str:
        return "".join(e["d"] for e in self.events(run_id) if e.get("k") == "out")

    def wait_for(self, cond, timeout: float = 300, what: str = "condition", run_id: Optional[str] = None):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = cond()
            if value:
                return value
            time.sleep(0.5)
        detail = ""
        if run_id:
            detail = f"\nstate: {json.dumps(self.state(run_id), indent=1)}\nevents: {self.events(run_id)[-30:]}"
            log = self.sender_home / "runs" / run_id / "supervisor.log"
            if log.exists():
                detail += f"\nsupervisor.log:\n{log.read_text()[-3000:]}"
        for name in self.workers:
            detail += f"\n--- {name} log ---\n{self.worker_log(name)[-2000:]}"
        raise AssertionError(f"timed out waiting for {what}{detail}")

    def wait_done(self, run_id: str, timeout: float = 300) -> dict:
        return self.wait_for(
            lambda: self.state(run_id) if self.state(run_id).get("status") in ("succeeded", "failed", "killed") else None,
            timeout, f"run {run_id} to finish", run_id,
        )
