"""The machine that submits runs: a homie home folder plus helpers to drive the CLI."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import yaml

REPO = Path(__file__).resolve().parent.parent
TERMINAL = ("succeeded", "failed", "killed")


class Sender:
    def __init__(self, root: Path, secret: str, name: str = "sender"):
        self.root = Path(root)
        self.home = self.root / name
        self.home.mkdir(parents=True, exist_ok=True)
        self.secret = secret
        self.peers_file = self.root / "peers.json"
        if not self.peers_file.exists():
            self.peers_file.write_text("[]")
        (self.home / "config.yaml").write_text(yaml.dump({
            "name": name, "group_secret": secret, "worker_port": 1, "discovery_port": 1,
        }))

    def set_peers(self, peers: list[dict]) -> None:
        """[{name, ip, port}] the sender talks to (written atomically)."""
        tmp = self.peers_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(peers))
        os.replace(tmp, self.peers_file)

    def env(self, **extra) -> dict:
        env = dict(os.environ)
        env.update({
            "HOMIE_HOME": str(self.home),
            "HOMIE_STATIC_PEERS": str(self.peers_file),
            "PYTHONPATH": str(REPO),
            "PYTHONUNBUFFERED": "1",
            "COLUMNS": "200",
        })
        env.update(extra)
        return env

    # ------------------------------------------------------------------

    def homie(self, *args: str, cwd: Path, timeout: float = 600, check: bool = False) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, "-m", "homie.cli", *args],
            cwd=str(cwd), env=self.env(), capture_output=True, text=True, timeout=timeout,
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

    def start_map(self, *args: str, cwd: Path) -> list[str]:
        out = self.homie("map", "--detach", *args, cwd=cwd, check=True).stdout
        for line in out.splitlines():
            if line.startswith("Started "):
                return line.split(":", 1)[1].split()
        raise AssertionError(f"no run ids in output:\n{out}")

    def run_dir(self, run_id: str) -> Path:
        return self.home / "runs" / run_id

    def state(self, run_id: str) -> dict:
        try:
            return json.loads((self.run_dir(run_id) / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def spec(self, run_id: str) -> dict:
        try:
            return json.loads((self.run_dir(run_id) / "spec.json").read_text())
        except (OSError, ValueError):
            return {}

    def events(self, run_id: str) -> list[dict]:
        path = self.run_dir(run_id) / "events.jsonl"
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

    def supervisor_log(self, run_id: str) -> str:
        try:
            return (self.run_dir(run_id) / "supervisor.log").read_text()
        except OSError:
            return ""

    def wait_for(self, cond: Callable, timeout: float = 300, what: str = "condition",
                 run_id: Optional[str] = None, extra: Callable[[], str] = lambda: ""):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = cond()
            if value:
                return value
            time.sleep(0.5)
        detail = ""
        if run_id:
            detail = (f"\nstate: {json.dumps(self.state(run_id), indent=1)[:3000]}"
                      f"\nevents: {self.events(run_id)[-20:]}"
                      f"\nsupervisor.log:\n{self.supervisor_log(run_id)[-2000:]}")
        raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}{detail}{extra()}")

    def wait_done(self, run_id: str, timeout: float = 600, extra: Callable[[], str] = lambda: "") -> dict:
        return self.wait_for(
            lambda: self.state(run_id) if self.state(run_id).get("status") in TERMINAL else None,
            timeout, f"run {run_id} to finish", run_id, extra,
        )

    def kill_all_supervisors(self) -> None:
        runs = self.home / "runs"
        if not runs.exists():
            return
        for st in runs.glob("*/state.json"):
            try:
                data = json.loads(st.read_text())
                if data.get("pid") and data.get("status") not in TERMINAL:
                    os.kill(data["pid"], 9)
            except (OSError, ValueError):
                pass
