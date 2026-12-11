"""Networks of homie workers to test against: local processes, or rented Lambda GPUs.

Both look the same to the scenarios: named workers reachable from the sender
through a link that can be cut (to simulate partitions), plus ways to stop a
worker gracefully (preempt), kill it outright (crash), and bring it back.
"""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import yaml

from .lambda_api import LambdaError
from .proxy import TcpProxy
from .sender import REPO, Sender

LEDGER = Path.home() / ".homie-cloudtest" / "ledger.json"
NAME_PREFIX = "homie-ct-"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, timeout: float, alive: Callable[[], bool] = lambda: True) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and alive():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


class Cluster:
    gpu = False  # workers have NVIDIA GPUs
    names: list[str]

    def __init__(self, root: Path, log: Callable[[str], None] = print):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.secret = secrets.token_urlsafe(16)
        self.sender = Sender(self.root, self.secret)
        self.log = log
        self.names = []

    def start(self) -> None: ...
    def preempt(self, name: str) -> None: ...
    def crash(self, name: str) -> None: ...
    def restart(self, name: str) -> None: ...
    def partition(self, name: str, mode: str = "blackhole") -> None: ...
    def heal(self, name: str) -> None: ...
    def close(self) -> None: ...

    def cost(self) -> float:
        return 0.0

    def describe(self) -> dict:
        return {"provider": "none", "workers": self.names}

    def local_port(self, name: str) -> int:
        raise NotImplementedError

    def worker_jobs(self, name: str) -> Optional[list[dict]]:
        """Jobs on a worker as it reports them, or None if unreachable."""
        from homie.client import Client
        from homie.config import HomieConfig
        from homie.scheduler import Peer
        client = Client(HomieConfig(name="cloudtest", group_secret=self.secret))
        return client.list_jobs(Peer(name=name, ip="127.0.0.1", port=self.local_port(name)), timeout=5)

    def _publish(self) -> None:
        self.sender.set_peers([{"name": n, "ip": "127.0.0.1", "port": self.local_port(n)} for n in self.names])


# ----------------------------------------------------------------------
# Local: worker processes on this machine (Docker, CPU), each behind a proxy
# ----------------------------------------------------------------------

class LocalCluster(Cluster):
    def __init__(self, root: Path, n: int = 3, log: Callable[[str], None] = print, **worker_config):
        super().__init__(root, log)
        self.n = n
        self.worker_config = worker_config
        self.workers: dict[str, dict] = {}

    def start(self) -> None:
        for i in range(self.n):
            name = f"local{i + 1}"
            port = free_port()
            home = self.root / name
            home.mkdir(parents=True, exist_ok=True)
            cfg = {
                "name": name, "worker_port": port, "discovery_port": free_port(),
                "group_secret": self.secret, "container_timeout": 0,
                "container_cpu_limit": 2.0, "container_memory_limit": "3g",
                "checkpoint_poll_seconds": 1.0, "preempt_grace_seconds": 15,
                "result_retention": 3600,
            }
            cfg.update(self.worker_config)
            (home / "config.yaml").write_text(yaml.dump(cfg))
            proxy = TcpProxy("127.0.0.1", port)
            self.workers[name] = {"port": port, "home": home, "proxy": proxy, "proc": None}
            self.names.append(name)
            self._spawn(name)
        self._publish()
        self.log(f"started {self.n} local workers")

    def _spawn(self, name: str) -> None:
        w = self.workers[name]
        env = dict(os.environ, HOMIE_HOME=str(w["home"]), PYTHONPATH=str(REPO), PYTHONUNBUFFERED="1")
        env.pop("HOMIE_STATIC_PEERS", None)
        log = open(self.root / f"{name}.log", "ab")
        w["proc"] = subprocess.Popen([sys.executable, "-m", "homie.cli", "serve", "--no-discovery"],
                                     env=env, stdout=log, stderr=subprocess.STDOUT)
        if not wait_port(w["port"], 60, lambda: w["proc"].poll() is None):
            raise RuntimeError(f"{name} didn't start: {(self.root / f'{name}.log').read_text()[-2000:]}")

    def local_port(self, name: str) -> int:
        return self.workers[name]["proxy"].port

    def preempt(self, name: str) -> None:
        p = self.workers[name]["proc"]
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=300)

    def crash(self, name: str) -> None:
        p = self.workers[name]["proc"]
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=30)
        _docker_rm_worker(name)  # a power cut takes the containers too

    def restart(self, name: str) -> None:
        if self.workers[name]["proc"].poll() is None:
            return
        self._spawn(name)

    def partition(self, name: str, mode: str = "blackhole") -> None:
        self.workers[name]["proxy"].cut(mode)

    def heal(self, name: str) -> None:
        self.workers[name]["proxy"].heal()

    def describe(self) -> dict:
        return {"provider": "local", "workers": {n: "CPU (Docker)" for n in self.names}}

    def close(self) -> None:
        self.sender.kill_all_supervisors()
        for name, w in self.workers.items():
            if w["proc"] and w["proc"].poll() is None:
                w["proc"].kill()
                w["proc"].wait()
            w["proxy"].close()
            _docker_rm_worker(name)


def _docker_rm_worker(name: str) -> None:
    try:
        import docker
        for c in docker.from_env().containers.list(all=True, filters={"label": f"homie.worker={name}"}):
            c.remove(force=True)
    except Exception:
        pass


# ----------------------------------------------------------------------
# Lambda Cloud: rented GPU VMs, reached through SSH tunnels
# ----------------------------------------------------------------------

def _ledger_load() -> dict:
    try:
        return json.loads(LEDGER.read_text())
    except (OSError, ValueError):
        return {"instances": {}, "ssh_keys": {}}


def _ledger_save(data: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, LEDGER)


class SshTunnel:
    """ssh -L 127.0.0.1:<local> -> instance:<remote>, kept alive.

    Partitions are made by a TcpProxy in front of it, never by touching the
    tunnel: pausing or killing ssh raced with reopening it, and an orphaned
    tunnel kept the "cut" link working.
    """

    def __init__(self, ssh_base: list[str], host: str, remote_port: int):
        self.ssh_base, self.host, self.remote_port = ssh_base, host, remote_port
        self.port = free_port()
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        with self._lock:
            self._open()

    def _open(self) -> None:
        self.proc = subprocess.Popen(
            self.ssh_base + ["-N", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
                             "-L", f"127.0.0.1:{self.port}:127.0.0.1:{self.remote_port}", self.host],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ok = wait_port(self.port, 30, lambda: self.proc.poll() is None)
        time.sleep(1)
        if not ok or self.proc.poll() is not None:  # e.g. the port was taken by another process
            self.proc.kill()
            raise RuntimeError(f"SSH tunnel to {self.host} didn't come up")

    def ensure(self) -> None:
        """Reopen the tunnel if ssh exited (e.g. the instance rebooted its network)."""
        with self._lock:
            if self.proc.poll() is not None:
                self._open()

    def close(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()


class LambdaCluster(Cluster):
    gpu = True
    REMOTE_PORT = 5556

    def __init__(self, root: Path, n: int, budget: float, log: Callable[[str], None] = print,
                 instance_type: Optional[str] = None, max_price: float = 1.5, run_tag: Optional[str] = None):
        super().__init__(root, log)
        from .lambda_api import LambdaAPI
        self.api = LambdaAPI()
        self.n, self.budget = n, budget
        self.instance_type, self.max_price = instance_type, max_price
        self.tag = run_tag or time.strftime("%m%d-%H%M%S")
        self.instances: dict[str, dict] = {}  # name -> {id, ip, price, type, region, launched, ended}
        self.tunnels: dict[str, SshTunnel] = {}
        self.proxies: dict[str, TcpProxy] = {}  # in front of each tunnel; cut to make partitions
        self.key_path = self.root / "id_ed25519"
        self.key_name = f"{NAME_PREFIX}{self.tag}"
        self.key_id: Optional[str] = None
        self._closed = False
        self._watch_stop = threading.Event()

    # ---- ssh -------------------------------------------------------------

    def _ssh_base(self) -> list[str]:
        return ["ssh", "-i", str(self.key_path), "-o", "BatchMode=yes", "-o", "LogLevel=ERROR",
                "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.root / 'known_hosts'}",
                "-o", "ConnectTimeout=10"]

    def ssh(self, name: str, command: str, timeout: float = 600, check: bool = True) -> subprocess.CompletedProcess:
        host = f"ubuntu@{self.instances[name]['ip']}"
        r = subprocess.run(self._ssh_base() + [host, command], capture_output=True, text=True, timeout=timeout)
        if check and r.returncode != 0:
            raise RuntimeError(f"{name}: `{command}` failed ({r.returncode}): {r.stdout[-1500:]} {r.stderr[-1500:]}")
        return r

    def scp(self, name: str, local: Path, remote: str) -> None:
        host = f"ubuntu@{self.instances[name]['ip']}"
        base = ["scp"] + self._ssh_base()[1:]
        subprocess.run(base + [str(local), f"{host}:{remote}"], check=True, capture_output=True, timeout=600)

    # ---- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        offers = [o for o in self.api.available() if o["price"] <= self.max_price
                  and (not self.instance_type or o["name"] == self.instance_type)]
        if not offers:
            raise SystemExit(f"No Lambda GPU instances available under ${self.max_price}/h"
                             + (f" of type {self.instance_type}" if self.instance_type else ""))
        hourly = offers[0]["price"] * self.n
        self.log(f"cheapest: {offers[0]['description']} ${offers[0]['price']:.2f}/h in {offers[0]['region']}; "
                 f"{self.n} of them ≈ ${hourly:.2f}/h, budget ${self.budget:.2f} (≈{self.budget / hourly:.1f} h)")
        if hourly * 0.5 > self.budget:
            raise SystemExit("Budget doesn't cover even 30 minutes; raise --budget or lower --gpus")

        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", self.key_name, "-f", str(self.key_path)],
                       check=True, input="y\n", text=True, capture_output=True)
        self.key_id = self.api.add_ssh_key(self.key_name, (self.key_path.with_suffix(".pub")).read_text().strip())
        ledger = _ledger_load()
        ledger["ssh_keys"][self.key_id] = {"name": self.key_name, "created": time.time()}
        _ledger_save(ledger)

        for i in range(self.n):
            offers = [o for o in self.api.available() if o["price"] <= self.max_price
                      and (not self.instance_type or o["name"] == self.instance_type)]
            if not offers:
                raise RuntimeError(f"capacity ran out after {i} instance(s)")
            name = f"gpu{i + 1}"
            iid = None
            for o in offers:  # capacity can vanish between listing and launching: try the next offer
                try:
                    iid = self.api.launch(o["name"], o["region"], self.key_name, f"{NAME_PREFIX}{self.tag}-{name}")
                    break
                except LambdaError as e:
                    if e.status in (401, 403):
                        # Account problems (billing, permissions) won't go away by trying other GPUs
                        raise RuntimeError(f"Lambda refused to launch: {e}") from None
                    self.log(f"couldn't launch {o['name']} in {o['region']}: {e}")
            if iid is None:
                raise RuntimeError(f"no capacity for instance {i + 1}")
            self.instances[name] = {"id": iid, "ip": None, "price": o["price"], "type": o["name"],
                                    "gpu": o["description"], "region": o["region"], "launched": time.time(), "ended": None}
            ledger = _ledger_load()
            ledger["instances"][iid] = {"name": name, "tag": self.tag, "price": o["price"], "launched": time.time()}
            _ledger_save(ledger)  # recorded before anything else can fail, so cleanup finds it
            self.names.append(name)
            self.log(f"launched {name}: {o['description']} in {o['region']} (${o['price']:.2f}/h) id={iid}")

        threading.Thread(target=self._budget_watch, daemon=True).start()
        self._wait_active()
        errors = []

        def setup(name: str) -> None:
            try:
                self._setup(name)
            except Exception as e:
                errors.append(f"{name}: {e}")

        threads = [threading.Thread(target=setup, args=(n,)) for n in self.names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            raise RuntimeError("setup failed: " + "; ".join(errors))
        self._publish()
        threading.Thread(target=self._tunnel_watch, daemon=True).start()

    def _wait_active(self, timeout: float = 1200) -> None:
        deadline = time.time() + timeout
        pending = set(self.names)
        while pending and time.time() < deadline:
            for name in list(pending):
                info = self.api.instance(self.instances[name]["id"])
                status = info.get("status")
                if status == "active" and info.get("ip"):
                    self.instances[name]["ip"] = info["ip"]
                    pending.discard(name)
                    self.log(f"{name} active at {info['ip']}")
                elif status in ("terminated", "unhealthy", "preempted"):
                    raise RuntimeError(f"{name} went {status} while booting")
            if pending:
                time.sleep(10)
        if pending:
            raise RuntimeError(f"instances never became active: {sorted(pending)}")

    def _code_tarball(self) -> Path:
        tar_path = self.root / "homie-src.tgz"
        if not tar_path.exists():
            with tarfile.open(tar_path, "w:gz") as tar:
                for item in ("homie", "pyproject.toml", "README.md"):
                    tar.add(REPO / item, arcname=f"homie-src/{item}",
                            filter=lambda ti: None if "__pycache__" in ti.name else ti)
        return tar_path

    def _setup(self, name: str) -> None:
        deadline = time.time() + 300
        while True:  # sshd comes up a little after "active"
            r = self.ssh(name, "true", timeout=30, check=False)
            if r.returncode == 0:
                break
            if time.time() > deadline:
                raise RuntimeError(f"no SSH: {r.stderr[-300:]}")
            time.sleep(5)
        self.scp(name, self._code_tarball(), "homie-src.tgz")
        self.scp(name, Path(__file__).parent / "homie-ctl.sh", "homie-ctl.sh")
        env = f"NAME={name}\nSECRET={self.secret}\nPORT={self.REMOTE_PORT}\n"
        self.ssh(name, f"rm -rf homie-src && tar xzf homie-src.tgz && chmod +x homie-ctl.sh && "
                       f"printf '{env}' > homie-ctl.env")
        out = self.ssh(name, "./homie-ctl.sh setup", timeout=1200).stdout.strip().splitlines()
        self.log(f"{name}: {out[-1] if out else 'set up'}")
        self.ssh(name, "./homie-ctl.sh start", timeout=120)
        self.tunnels[name] = SshTunnel(self._ssh_base(), f"ubuntu@{self.instances[name]['ip']}", self.REMOTE_PORT)
        self.proxies[name] = TcpProxy("127.0.0.1", self.tunnels[name].port)

    def local_port(self, name: str) -> int:
        return self.proxies[name].port

    # ---- chaos -------------------------------------------------------------

    def preempt(self, name: str) -> None:
        self.ssh(name, "./homie-ctl.sh stop", timeout=400)

    def crash(self, name: str) -> None:
        self.ssh(name, "./homie-ctl.sh crash", timeout=120)

    def restart(self, name: str) -> None:
        self.ssh(name, "./homie-ctl.sh start", timeout=120)

    def partition(self, name: str, mode: str = "blackhole") -> None:
        self.proxies[name].cut(mode)

    def heal(self, name: str) -> None:
        self.proxies[name].heal()

    def _tunnel_watch(self) -> None:
        while not self._watch_stop.wait(10):
            for t in list(self.tunnels.values()):
                try:
                    t.ensure()
                except Exception:
                    pass

    # ---- money ---------------------------------------------------------------

    def cost(self) -> float:
        now = time.time()
        return sum(i["price"] * ((i["ended"] or now) - i["launched"]) / 3600 for i in self.instances.values())

    def _budget_watch(self) -> None:
        """Stop everything before the budget runs out (with ~10 minutes of margin for teardown)."""
        while not self._watch_stop.wait(20):
            hourly = sum(i["price"] for i in self.instances.values() if not i["ended"])
            if self.cost() + hourly * 10 / 60 >= self.budget:
                self.log(f"BUDGET: ${self.cost():.2f} spent of ${self.budget:.2f}; stopping the test now")
                os.kill(os.getpid(), signal.SIGINT)  # main thread unwinds and tears down
                return

    def describe(self) -> dict:
        return {
            "provider": "lambda",
            "workers": {n: f"{i['gpu']} ({i['type']}, {i['region']}, ${i['price']:.2f}/h)" for n, i in self.instances.items()},
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._watch_stop.set()
        self.sender.kill_all_supervisors()
        for p in self.proxies.values():
            p.close()
        for t in self.tunnels.values():
            t.close()
        ids = [i["id"] for i in self.instances.values()]
        if ids:
            self.log(f"terminating {len(ids)} instance(s)")
            try:
                self.api.terminate(ids)
            except Exception as e:
                self.log(f"TERMINATE FAILED: {e}. Run `python -m cloudtest cleanup` now.")
                raise
            now = time.time()
            for i in self.instances.values():
                i["ended"] = i["ended"] or now
            ledger = _ledger_load()
            for iid in ids:
                ledger["instances"].pop(iid, None)
            _ledger_save(ledger)
        if self.key_id:
            try:
                self.api.delete_ssh_key(self.key_id)
                ledger = _ledger_load()
                ledger["ssh_keys"].pop(self.key_id, None)
                _ledger_save(ledger)
            except Exception:
                pass


def cleanup(log: Callable[[str], None] = print) -> None:
    """Terminate every instance and key this tool may have left behind."""
    from .lambda_api import LambdaAPI
    api = LambdaAPI()
    ledger = _ledger_load()
    ids = set(ledger["instances"])
    for inst in api.instances():
        if (inst.get("name") or "").startswith(NAME_PREFIX) and inst.get("status") not in ("terminated", "terminating"):
            ids.add(inst["id"])
    live = {i["id"] for i in api.instances() if i.get("status") not in ("terminated", "terminating")}
    ids &= live
    if ids:
        log(f"terminating {len(ids)} instance(s): {', '.join(sorted(ids))}")
        api.terminate(sorted(ids))
    else:
        log("no instances to terminate")
    for key in api.ssh_keys():
        if (key.get("name") or "").startswith(NAME_PREFIX):
            api.delete_ssh_key(key["id"])
            log(f"deleted ssh key {key['name']}")
    _ledger_save({"instances": {}, "ssh_keys": {}})
