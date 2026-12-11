"""Which peer should run a job, and where peers come from."""

import json
import os
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

from .config import HomieConfig, homie_dir
from .protocol import PROTO_VERSION

GPU_TYPES = ("cuda", "mps", "any")
PEER_CACHE_MAX_AGE = 10.0
WARM_ENV_BONUS = 10.0  # skipping a dependency build is worth ~10 GB of GPU memory
WARM_DATA_BONUS = 10.0


@dataclass
class Peer:
    """A peer on the network, as its heartbeat describes it."""

    name: str
    ip: str
    port: int
    cpu_percent_used: float = 0.0
    ram_free_gb: float = 0.0
    ram_total_gb: float = 0.0
    gpu_name: Optional[str] = None
    gpu_memory_free_gb: Optional[float] = None
    status: str = "idle"  # idle, busy or draining
    last_seen: float = field(default_factory=time.time)
    # Added in protocol 2; peers on older versions leave these at the defaults
    proto: int = 1
    cpu_count: int = 0
    cpu_limit: float = 0.0
    mem_limit: str = ""
    timeout: int = 0
    gpu_count: int = 0
    gpu_memory_total_gb: Optional[float] = None
    docker: bool = False
    gpu_passthrough: bool = False  # NVIDIA GPUs usable inside Docker
    accelerator: Optional[str] = None  # "cuda", "mps" or None
    native: bool = False  # runs jobs outside Docker
    network_jobs: bool = False
    builds: bool = False
    envs: list = field(default_factory=list)  # cached dependency envs
    datasets: list = field(default_factory=list)  # cached datasets
    running: int = 0
    max_jobs: int = 1

    @property
    def is_alive(self) -> bool:
        return time.time() - self.last_seen < 30.0  # forgiving for flaky wifi

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @staticmethod
    def from_dict(d: dict, last_seen: Optional[float] = None) -> "Peer":
        known = {f.name for f in fields(Peer)}
        data = {k: v for k, v in d.items() if k in known}
        data["last_seen"] = last_seen if last_seen is not None else d.get("last_seen", time.time())
        data.setdefault("ip", d.get("ip", ""))
        return Peer(**data)

    @property
    def gpu_label(self) -> Optional[str]:
        if not self.gpu_name:
            return None
        n = f"{self.gpu_count}× " if self.gpu_count > 1 else ""
        return f"{n}{self.gpu_name}"


@dataclass
class Requirements:
    """What a run needs from a peer."""

    gpu: bool = False
    gpu_type: str = "cuda"  # cuda (NVIDIA: Docker, or native where allowed), mps (Apple, native), any
    gpu_mem_gb: float = 0.0
    network: bool = False
    needs_build: bool = False
    env_ids: list = field(default_factory=list)  # the run's env id per runtime
    data_id: Optional[str] = None
    peer: Optional[str] = None  # only this peer

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @staticmethod
    def from_dict(d: dict) -> "Requirements":
        known = {f.name for f in fields(Requirements)}
        return Requirements(**{k: v for k, v in d.items() if k in known})

    def describe(self) -> str:
        if not self.gpu:
            return "CPU"
        kind = {"cuda": "NVIDIA GPU", "mps": "Apple GPU", "any": "GPU"}[self.gpu_type]
        return f"{kind} with {self.gpu_mem_gb:g} GB free" if self.gpu_mem_gb else kind


def runtime_for(peer: Peer, req: Requirements) -> tuple[Optional[str], str]:
    """(runtime, "") if the peer can run the job, else (None, reason)."""
    if req.peer and peer.name != req.peer:
        return None, "not the requested peer"
    if peer.proto < PROTO_VERSION:
        return None, "runs an older homie version"
    if peer.status != "idle":
        return None, peer.status
    if req.network and not peer.network_jobs:
        return None, "doesn't allow internet access for jobs"

    runtime = None
    if req.gpu:
        kinds = ("cuda", "mps") if req.gpu_type == "any" else (req.gpu_type,)
        if "cuda" in kinds and (peer.gpu_memory_free_gb or 0) >= req.gpu_mem_gb:
            if peer.docker and peer.gpu_passthrough:
                runtime = "docker"
            elif peer.native and peer.accelerator == "cuda":
                runtime = "native"  # e.g. a cloud GPU container with no Docker inside
        if runtime is None and "mps" in kinds and peer.native and peer.accelerator == "mps":
            if peer.ram_free_gb >= req.gpu_mem_gb:  # unified memory
                runtime = "native"
        if runtime is None:
            if peer.gpu_name and req.gpu_mem_gb:
                return None, f"not enough free GPU memory"
            return None, f"no usable {req.describe()}"
    else:
        if peer.docker:
            runtime = "docker"
        elif peer.native:
            runtime = "native"
        else:
            return None, "has no Docker"

    if req.needs_build and not peer.builds and not set(req.env_ids) & set(peer.envs):
        return None, "doesn't build dependency environments"
    return runtime, ""


def score(peer: Peer, req: Requirements) -> float:
    if req.gpu:
        mem = peer.gpu_memory_free_gb if peer.accelerator == "cuda" or peer.gpu_passthrough else peer.ram_free_gb
        s = (mem or 0) + 2.0 * max(peer.gpu_count, 1)
    else:
        cores = min(peer.cpu_limit or 2.0, peer.cpu_count or 2) * (1 - peer.cpu_percent_used / 100)
        s = 2.0 * cores + 0.25 * min(peer.ram_free_gb, 32.0)
    if set(req.env_ids) & set(peer.envs):
        s += WARM_ENV_BONUS
    if req.data_id and req.data_id in peer.datasets:
        s += WARM_DATA_BONUS
    return s


def choose(
    peers: list[Peer], req: Requirements, avoid: set[str] = frozenset()
) -> Optional[tuple[Peer, str]]:
    """Best (peer, runtime) for the job, skipping names in `avoid`; None if nobody fits."""
    options = []
    for p in peers:
        if p.name in avoid:
            continue
        rt, _ = runtime_for(p, req)
        if rt:
            options.append((score(p, req), p.name, p, rt))
    if not options:
        return None
    options.sort(key=lambda o: (-o[0], o[1]))
    return options[0][2], options[0][3]


def why_none(peers: list[Peer], req: Requirements, avoid: set[str] = frozenset()) -> str:
    """One line on why no peer fits, e.g. 'alice: busy; bob: no usable NVIDIA GPU'."""
    if not peers:
        return "no peers online"
    reasons = []
    for p in sorted(peers, key=lambda p: p.name):
        if p.name in avoid:
            reasons.append(f"{p.name}: cooling down after a failure")
            continue
        _, why = runtime_for(p, req)
        if why and why != "not the requested peer":
            reasons.append(f"{p.name}: {why}")
    if req.peer and not any(p.name == req.peer for p in peers):
        reasons.insert(0, f"{req.peer} is offline")
    return "; ".join(reasons) or "no peer fits"


def pick_best_peer(peers: list[Peer], require_gpu: bool = False) -> Optional[Peer]:
    """Best idle peer for a simple job (kept for callers that only need a peer)."""
    c = choose(peers, Requirements(gpu=require_gpu, gpu_type="any" if require_gpu else "cuda"))
    return c[0] if c else None


# ----------------------------------------------------------------------
# Where peers come from
# ----------------------------------------------------------------------

def peer_cache_file() -> Path:
    return homie_dir() / "peer_cache.json"


def read_peer_cache(max_age: float = PEER_CACHE_MAX_AGE) -> Optional[list[Peer]]:
    """Peers seen by a running `homie up`, or None if it isn't running."""
    f = peer_cache_file()
    try:
        data = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if time.time() - data.get("timestamp", 0) > max_age:
        return None
    try:
        return [Peer.from_dict(p) for p in data.get("peers", [])]
    except TypeError:
        return None


def static_peer_addresses() -> Optional[list[dict]]:
    """Addresses from HOMIE_STATIC_PEERS (a JSON file of [{name, ip, port}]), if set.

    Used where UDP discovery can't work (some clouds, tests): each address is
    asked directly for its status.
    """
    path = os.environ.get("HOMIE_STATIC_PEERS")
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    return [d for d in data if isinstance(d, dict) and "ip" in d and "port" in d]


class PeerSource:
    """Live view of the network for long-running code (the run supervisor)."""

    def __init__(self, config: HomieConfig):
        self.config = config
        self._discovery = None
        self._started = 0.0

    def peers(self) -> list[Peer]:
        static = static_peer_addresses()
        if static is not None:
            from .client import Client
            client = Client(self.config)
            found = []
            for addr in static:
                info = client.info(addr["ip"], int(addr["port"]), timeout=3)
                if info:
                    info["ip"], info["port"] = addr["ip"], int(addr["port"])
                    found.append(Peer.from_dict(info, last_seen=time.time()))
            return found

        cached = read_peer_cache()
        if cached is not None:
            return cached

        if self._discovery is None:
            from .discovery import Discovery
            self._discovery = Discovery(self.config)
            self._discovery.start(listen=False)
            self._started = time.time()
        wait = self.config.heartbeat_interval * 1.5 - (time.time() - self._started)
        if wait > 0:
            time.sleep(wait)
        return self._discovery.get_peers()

    def close(self) -> None:
        if self._discovery is not None:
            self._discovery.stop()
            self._discovery = None
