"""UDP broadcast discovery and peer tracking."""

import hashlib
import hmac
import json
import socket
import threading
import time
from typing import Callable, Optional

from .config import HomieConfig, homie_dir
from .protocol import PROTO_VERSION
from .scheduler import Peer, peer_cache_file, pick_best_peer  # noqa: F401 (Peer re-exported)
from .utils import get_local_ip, get_system_stats

MAX_HEARTBEAT_BYTES = 65507


def sign_heartbeat(data: dict, secret: str) -> str:
    """Sign heartbeat data with group secret."""
    msg = json.dumps(data, sort_keys=True).encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_heartbeat(data: dict, signature: str, secret: str) -> bool:
    """Verify heartbeat signature."""
    expected = sign_heartbeat(data, secret)
    return hmac.compare_digest(expected, signature)


class Discovery:
    """UDP broadcast discovery service with direct peer support."""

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
        self._direct_peers: list[str] = []  # List of IPs to send direct heartbeats to
        self._lock = threading.Lock()
        self._running = False
        self._status = "idle"

        self._broadcast_thread: Optional[threading.Thread] = None
        self._listen_thread: Optional[threading.Thread] = None
        self._cleanup_thread: Optional[threading.Thread] = None

        self._broadcast_socket: Optional[socket.socket] = None
        self._listen_socket: Optional[socket.socket] = None

        # Load direct peers from config file
        self._load_direct_peers()

    def start(self, listen: bool = True) -> None:
        """Start the discovery service.

        Args:
            listen: If True, also broadcast our own heartbeat (for homie up).
                   If False, only listen for other peers (for homie peers/run).
        """
        if self._running:
            return

        self._running = True
        self._listen_mode = listen

        # Listen socket shares the discovery port (SO_REUSEPORT), so a
        # one-off `homie peers` can hear heartbeats even while `homie up`
        # runs on the same machine.
        self._listen_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self._listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._listen_socket.bind(("", self.config.discovery_port))
        self._listen_socket.settimeout(1.0)

        self._listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._listen_thread.start()
        self._cleanup_thread.start()

        if listen:
            # Only a running daemon announces itself: a one-off command
            # isn't a worker and must not show up as an available peer.
            self._broadcast_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._broadcast_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._broadcast_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._broadcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True)
            self._broadcast_thread.start()

    def stop(self) -> None:
        """Stop the discovery service."""
        self._running = False

        if self._broadcast_socket:
            self._broadcast_socket.close()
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

    def _build_heartbeat(self) -> dict:
        """Build heartbeat message."""
        if self.info_fn:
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
        hb["timestamp"] = time.time()
        return hb

    def _load_direct_peers(self) -> None:
        """Load direct peer IPs from ~/.homie/peers file."""
        peers_file = homie_dir() / "peers"
        if peers_file.exists():
            content = peers_file.read_text().strip()
            self._direct_peers = [ip.strip() for ip in content.split("\n") if ip.strip()]

    def add_direct_peer(self, ip: str) -> None:
        """Add a direct peer IP and save to file."""
        if ip not in self._direct_peers:
            self._direct_peers.append(ip)
            peers_file = homie_dir() / "peers"
            peers_file.parent.mkdir(parents=True, exist_ok=True)
            peers_file.write_text("\n".join(self._direct_peers) + "\n")

    def remove_direct_peer(self, ip: str) -> None:
        """Remove a direct peer IP."""
        if ip in self._direct_peers:
            self._direct_peers.remove(ip)
            peers_file = homie_dir() / "peers"
            if self._direct_peers:
                peers_file.write_text("\n".join(self._direct_peers) + "\n")
            elif peers_file.exists():
                peers_file.unlink()

    def _broadcast_loop(self) -> None:
        """Broadcast heartbeat periodically."""
        while self._running:
            try:
                heartbeat = self._build_heartbeat()
                signature = sign_heartbeat(heartbeat, self.config.group_secret)

                message = json.dumps({"heartbeat": heartbeat, "sig": signature}).encode()

                # Send broadcast (for networks that support it)
                self._broadcast_socket.sendto(
                    message,
                    ("<broadcast>", self.config.discovery_port),
                )

                # Also send directly to known peers (for networks that block broadcast)
                for peer_ip in self._direct_peers:
                    try:
                        self._broadcast_socket.sendto(
                            message,
                            (peer_ip, self.config.discovery_port),
                        )
                    except Exception:
                        pass
            except Exception:
                pass

            time.sleep(self.config.heartbeat_interval)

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

    def _handle_message(self, data: bytes, addr: tuple) -> None:
        """Handle incoming heartbeat message."""
        try:
            payload = json.loads(data.decode())
            heartbeat = payload.get("heartbeat", {})
            signature = payload.get("sig", "")

            # Verify signature
            if not verify_heartbeat(heartbeat, signature, self.config.group_secret):
                return  # Invalid signature, ignore

            # Ignore our own broadcasts
            if heartbeat.get("name") == self.config.name:
                return

            peer = Peer.from_dict(heartbeat, last_seen=time.time())
            # Trust the address the packet came from over the one it claims
            if peer.ip in ("", "127.0.0.1") and addr:
                peer.ip = addr[0]

            with self._lock:
                is_new = peer.name not in self._peers
                self._peers[peer.name] = peer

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
                    if self.on_peer_left:
                        self.on_peer_left(peer)
