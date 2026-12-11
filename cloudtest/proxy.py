"""A TCP forwarder that can be cut and restored, to simulate network partitions."""

import socket
import threading


class TcpProxy:
    """Forwards 127.0.0.1:<port> to target, with two kinds of outage.

    cut("reset"): every connection is closed and new ones are refused (a
    machine that's gone). cut("blackhole"): connections stay open but nothing
    gets through, and new ones hang (a dead link, the harder case).
    """

    def __init__(self, target_host: str, target_port: int, listen_port: int = 0):
        self.target = (target_host, target_port)
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", listen_port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._up = True
        self._blackhole = threading.Event()
        self._flowing = threading.Event()
        self._flowing.set()
        self._held: list[socket.socket] = []
        self._conns: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._closed:
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            if not self._up:
                if self._blackhole.is_set():
                    self._held.append(client)  # accepted, never answered
                else:
                    client.close()
                continue
            try:
                upstream = socket.create_connection(self.target, timeout=5)
                upstream.settimeout(None)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._conns |= {client, upstream}
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                self._flowing.wait()  # stalls while blackholed
                if self._closed:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
            with self._lock:
                self._conns.discard(src)
                self._conns.discard(dst)

    def cut(self, mode: str = "reset") -> None:
        self._up = False
        if mode == "blackhole":
            self._blackhole.set()
            self._flowing.clear()
            return
        self._drop_all()

    def _drop_all(self) -> None:
        with self._lock:
            conns = list(self._conns) + self._held
            self._held = []
        for s in conns:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def heal(self) -> None:
        # Connections stuck in a blackhole are dead by now on both ends: drop them
        if self._blackhole.is_set():
            self._drop_all()
            self._blackhole.clear()
        self._flowing.set()
        self._up = True

    def close(self) -> None:
        self._closed = True
        self._flowing.set()
        self._drop_all()
        self._sock.close()
