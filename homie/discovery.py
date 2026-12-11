"""Peer discovery: LAN broadcast, plus direct heartbeats for VPNs like Tailscale.

On one wifi, daemons find each other by UDP broadcast. Broadcasts don't cross
the internet or a VPN, so peers can also be reached directly:

- `homie add <ip-or-name>` lists an address in ~/.homie/peers; heartbeats are
  sent straight to it. The file is re-read while running.
- Whoever sends us a valid (signed) heartbeat gets ours back, so only one side
  of a pair needs to `homie add` the other.
- Heartbeats carry the addresses of the peers we know (gossip), so a new
  member who adds any one person in the group soon reaches everyone: a mesh.
- One-off commands (`homie peers`, `homie run`) send "client" heartbeats to
  direct peers so those answer them, without being listed as workers.

A peer's address is always the one its packets come from, never the one it
claims: a laptop on Tailscale reports its home-wifi IP, which is useless (or
someone else's machine) from anywhere else.
"""

import hashlib
import hmac
import ipaddress
import json
import os
import socket
import threading
import time
from typing import Callable, Optional

from .config import HomieConfig, homie_dir
from .protocol import PROTO_VERSION
from .scheduler import Peer, peer_cache_file, pick_best_peer  # noqa: F401 (Peer re-exported)
from .utils import get_local_ip, get_system_stats

MAX_HEARTBEAT_BYTES = 65507
MAX_GOSSIP = 64  # addresses shared per heartbeat
PEERS_FILE_CHECK = 3.0  # seconds between checks of ~/.homie/peers


def sign_heartbeat(data: dict, secret: str) -> str:
    """Sign heartbeat data with group secret."""
    msg = json.dumps(data, sort_keys=True).encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_heartbeat(data: dict, signature: str, secret: str) -> bool:
    """Verify heartbeat signature."""
    expected = sign_heartbeat(data, secret)
    return hmac.compare_digest(expected, signature)


# ----------------------------------------------------------------------
# ~/.homie/peers: one address per line, "host" or "host:port"
# ----------------------------------------------------------------------

def peers_file():
    return homie_dir() / "peers"


def parse_address(entry: str, default_port: int) -> tuple[str, int]:
    """'100.64.1.2', 'bobs-pc', 'bobs-pc.tail1234.ts.net:5560' -> (host, port).

    Raises ValueError for anything else (IPv6 isn't supported).
    """
    entry = entry.strip()
    host, port = entry, default_port
    if entry.count(":") == 1:
        host, p = entry.rsplit(":", 1)
        if not p.isdigit() or not 0 < int(p) < 65536:
            raise ValueError(f"bad port in {entry!r}")
        port = int(p)
    elif ":" in entry:
        raise ValueError(f"IPv6 addresses aren't supported: {entry!r}")
    try:
        ipaddress.IPv4Address(host)
        return host, port
    except ValueError:
        pass
    labels = host.rstrip(".").split(".")
    if not host or not all(l and len(l) <= 63 and all(c.isalnum() or c in "-_" for c in l) for l in labels) \
            or labels[-1].isdigit():
        raise ValueError(f"not an IP address or host name: {entry!r}")
    return host, port


def read_peers_file() -> list[str]:
    path = peers_file()
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in entries:
            entries.append(line)
    return entries


def write_peers_file(entries: list[str]) -> None:
    path = peers_file()
    if not entries:
        if path.exists():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(entries) + "\n", encoding="utf-8")


def _own_ipv4s() -> set[str]:
    ips = {"127.0.0.1"}
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET:
                    ips.add(a.address)
    except Exception:
        ips.add(get_local_ip())
    return ips


class Discovery:
    """Finds peers by LAN broadcast, direct heartbeats, replies and gossip."""

    def __init__(
        self,
        config: HomieConfig,
        on_peer_joined: Optional[Callable[[Peer], None]] = None,
        on_peer_left: Optional[Callable[[Peer], None]] = None,
        info_fn: Optional[Callable[[], dict]] = None,
    ):
        self.config = config
        self.info_fn = info_fn  # the worker's status, announced in each heartbeat
        self.on_peer_joined = on_peer_joined
        self.on_peer_left = on_peer_left

        self._peers: dict[str, Peer] = {}
        self._peer_addrs: dict[str, tuple[str, int]] = {}  # name -> (ip, discovery port)
        self._direct_peers: list[str] = []  # entries from ~/.homie/peers
        self._peers_file_mtime: Optional[float] = None
        # Addresses we send heartbeats to besides the direct ones: whoever
        # talked to us, and addresses other peers told us about. -> expiry time
        self._targets: dict[tuple[str, int], float] = {}
        self._lock = threading.Lock()
        self._running = False
        self._status = "idle"
        self._client = False  # one-off command: ask peers to answer, don't announce as a worker
        self._listen_port = config.discovery_port
        self._own_ips = _own_ipv4s()

        self._broadcast_thread: Optional[threading.Thread] = None
        self._listen_thread: Optional[threading.Thread] = None
        self._cleanup_thread: Optional[threading.Thread] = None

        self._broadcast_socket: Optional[socket.socket] = None
        self._listen_socket: Optional[socket.socket] = None

        self._reload_direct_peers()

    def start(self, listen: bool = True) -> None:
        """Start the discovery service.

        Args:
            listen: If True, announce this machine as a worker (homie up/serve).
                   If False, only find peers (homie peers/run, run supervisors):
                   nothing is broadcast, and direct peers are asked to answer.
        """
        if self._running:
            return

        self._running = True
        self._client = not listen

        # The listen socket shares the discovery port (SO_REUSEPORT), so a
        # one-off `homie peers` can hear broadcasts while `homie up` runs.
        self._listen_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            self._listen_socket.bind(("", self.config.discovery_port))
        except OSError:
            if listen:
                raise
            self._listen_socket.bind(("", 0))  # port taken (Windows): direct answers still arrive
        self._listen_port = self._listen_socket.getsockname()[1]
        self._listen_socket.settimeout(1.0)

        # Sent from the listen socket, so answers come back to a port we hear
        self._broadcast_socket = self._listen_socket

        self._listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._broadcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True)
        self._listen_thread.start()
        self._cleanup_thread.start()
        self._broadcast_thread.start()

    def stop(self) -> None:
        """Stop the discovery service."""
        self._running = False
        if self._listen_socket:
            self._listen_socket.close()

    def set_status(self, status: str) -> None:
        """Set current status (idle/busy)."""
        self._status = status

    def get_peers(self) -> list[Peer]:
        """Get list of all known alive peers."""
        with self._lock:
            return [p for p in self._peers.values() if p.is_alive]

    def write_peer_cache(self) -> None:
        """Write current peers to cache file for other commands to read."""
        cache_data = {"timestamp": time.time(), "peers": [p.to_dict() for p in self.get_peers()]}
        cache_file = peer_cache_file()
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache_data))
        tmp.replace(cache_file)

    def get_peer(self, name: str) -> Optional[Peer]:
        """Get a specific peer by name."""
        with self._lock:
            peer = self._peers.get(name)
            return peer if peer and peer.is_alive else None

    def get_best_peer(self, require_gpu: bool = False) -> Optional[Peer]:
        """Get the best available peer for running a job."""
        return pick_best_peer(self.get_peers(), require_gpu)

    # ------------------------------------------------------------------
    # Direct peers
    # ------------------------------------------------------------------

    def _reload_direct_peers(self) -> None:
        """Re-read ~/.homie/peers if it changed (so `homie add` works while running)."""
        path = peers_file()
        try:
            mtime = path.stat().st_mtime if path.exists() else None
        except OSError:
            return
        if mtime == self._peers_file_mtime:
            return
        self._peers_file_mtime = mtime
        self._direct_peers = read_peers_file()

    def add_direct_peer(self, entry: str) -> None:
        """Add a direct peer address and save it."""
        entries = read_peers_file()
        if entry not in entries:
            write_peers_file(entries + [entry])
        self._reload_direct_peers()

    def remove_direct_peer(self, entry: str) -> None:
        """Remove a direct peer address."""
        write_peers_file([e for e in read_peers_file() if e != entry])
        self._reload_direct_peers()

    def _direct_addresses(self) -> list[tuple[str, int]]:
        """Direct peers resolved to (ip, port); names are looked up each round."""
        out = []
        for entry in self._direct_peers:
            try:
                host, port = parse_address(entry, self.config.discovery_port)
                ip = socket.gethostbyname(host)
            except (ValueError, OSError):
                continue  # bad entry, or the name doesn't resolve right now (VPN down)
            out.append((ip, port))
        return out

    def _is_self(self, addr: tuple[str, int]) -> bool:
        return addr[0] in self._own_ips and addr[1] == self._listen_port

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    def _build_heartbeat(self) -> dict:
        """Build heartbeat message."""
        if self._client:
            hb = {"name": self.config.name, "client": True, "proto": PROTO_VERSION}
        elif self.info_fn:
            hb = dict(self.info_fn())
        else:
            stats = get_system_stats()
            hb = {
                "name": self.config.name,
                "ip": get_local_ip(),
                "port": self.config.worker_port,
                "proto": PROTO_VERSION,
                "cpu_percent_used": stats.cpu_percent_used,
                "ram_free_gb": round(stats.ram_free_gb, 2),
                "ram_total_gb": round(stats.ram_total_gb, 2),
                "gpu_name": stats.gpu_name,
                "gpu_memory_free_gb": round(stats.gpu_memory_free_gb, 2) if stats.gpu_memory_free_gb else None,
                "status": self._status,
            }
        hb["discovery_port"] = self._listen_port
        if not self._client:
            with self._lock:
                known = [f"{ip}:{port}" for name, (ip, port) in self._peer_addrs.items()
                         if name in self._peers and self._peers[name].is_alive]
            hb["known"] = known[:MAX_GOSSIP]
        hb["timestamp"] = time.time()
        return hb

    def _broadcast_loop(self) -> None:
        """Send heartbeats: broadcast (daemons only) and direct."""
        last_reload = 0.0
        while self._running:
            if time.time() - last_reload > PEERS_FILE_CHECK:
                self._reload_direct_peers()
                last_reload = time.time()
            try:
                heartbeat = self._build_heartbeat()
                signature = sign_heartbeat(heartbeat, self.config.group_secret)
                message = json.dumps({"heartbeat": heartbeat, "sig": signature}).encode()

                if not self._client:
                    try:
                        self._broadcast_socket.sendto(message, ("<broadcast>", self.config.discovery_port))
                    except OSError:
                        pass  # no broadcast-capable network (e.g. only a VPN)

                now = time.time()
                with self._lock:
                    for addr in [a for a, exp in self._targets.items() if exp < now]:
                        del self._targets[addr]
                    targets = set(self._targets)
                targets.update(self._direct_addresses())
                for addr in targets:
                    if self._is_self(addr):
                        continue
                    try:
                        self._broadcast_socket.sendto(message, addr)
                    except OSError:
                        pass
            except Exception:
                pass

            time.sleep(self.config.heartbeat_interval)

    # ------------------------------------------------------------------
    # Receiving
    # ------------------------------------------------------------------

    def _listen_loop(self) -> None:
        """Listen for heartbeats from other peers."""
        while self._running:
            try:
                data, addr = self._listen_socket.recvfrom(MAX_HEARTBEAT_BYTES)
                self._handle_message(data, addr)
            except socket.timeout:
                continue
            except Exception:
                pass

    def _remember(self, addr: tuple[str, int], ttl: float) -> None:
        """Send heartbeats to addr until ttl seconds from now (extends, never shortens)."""
        if self._is_self(addr):
            return
        expiry = time.time() + ttl
        with self._lock:
            if self._targets.get(addr, 0) < expiry:
                self._targets[addr] = expiry

    def _handle_message(self, data: bytes, addr: tuple) -> None:
        """Handle incoming heartbeat message."""
        try:
            payload = json.loads(data.decode())
            heartbeat = payload.get("heartbeat", {})
            signature = payload.get("sig", "")

            # Only group members (who know the secret) get any further
            if not verify_heartbeat(heartbeat, signature, self.config.group_secret):
                return
            if heartbeat.get("name") == self.config.name:
                return  # our own broadcast

            reply_port = int(heartbeat.get("discovery_port") or addr[1])
            reply_to = (addr[0], reply_port)
            # Answer whoever talks to us, so only one side has to `homie add`
            self._remember(reply_to, ttl=self.config.peer_timeout * 3)
            if heartbeat.get("client"):
                return  # a one-off command asking to hear from us, not a worker

            # Gossip: try the peers they know, so a group connects as a mesh
            for entry in heartbeat.get("known", [])[:MAX_GOSSIP]:
                try:
                    host, port = parse_address(str(entry), self.config.discovery_port)
                    ipaddress.IPv4Address(host)
                except ValueError:
                    continue
                self._remember((host, port), ttl=self.config.peer_timeout * 3)

            peer = Peer.from_dict(heartbeat, last_seen=time.time())
            # Always the address the packet came from: the one a peer claims
            # is its LAN address, which is wrong across Tailscale or the internet
            if addr and addr[0]:
                peer.ip = addr[0]

            with self._lock:
                is_new = peer.name not in self._peers
                self._peers[peer.name] = peer
                self._peer_addrs[peer.name] = reply_to

            if is_new and self.on_peer_joined:
                self.on_peer_joined(peer)

        except Exception:
            pass

    def _cleanup_loop(self) -> None:
        """Remove dead peers periodically."""
        while self._running:
            time.sleep(self.config.peer_timeout / 2)

            with self._lock:
                dead_peers = [
                    name for name, peer in self._peers.items()
                    if not peer.is_alive
                ]
                for name in dead_peers:
                    peer = self._peers.pop(name)
                    self._peer_addrs.pop(name, None)
                    if self.on_peer_left:
                        self.on_peer_left(peer)
