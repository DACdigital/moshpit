"""The one way out of a sandbox that may reach package registries: a proxy on a unix socket that tunnels https (CONNECT
to port 443) to the hosts netpolicy allows. It serves one command and ends with it.

It connects only to an address netpolicy judged, reads nothing of a tunnel, adds nothing to it, and logs host names
only."""

import asyncio
import contextlib
import logging
import os
import re
import select
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence

from moshpit import netpolicy

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 256  # in the whole life of one proxy
MAX_BYTES = 2 << 30    # both directions, all tunnels together
IDLE_SECONDS = 60.0
CONNECT_SECONDS = 20.0
MAX_HEAD = 8192
_TARGET = re.compile(r"([A-Za-z0-9._-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\]):443", re.ASCII)

Connect = Callable[[tuple[str, int]], socket.socket]


def _connect(address: tuple[str, int]) -> socket.socket:
    return socket.create_connection(address, CONNECT_SECONDS)


class _Proxy:
    def __init__(self, listener: socket.socket, hosts: Sequence[str] | None, refusals: list[str],
                 resolve: netpolicy.Resolve | None, connect: Connect, max_connections: int, max_bytes: int,
                 idle_seconds: float) -> None:
        self.listener, self.resolve, self.connect, self.refusals = listener, resolve, connect, refusals
        self.accepted = hosts is not None  # a person accepted this list; else it is the built-in one
        self.hosts = netpolicy.DEFAULT_HOSTS if hosts is None else tuple(hosts)
        self.max_connections, self.left, self.idle = max_connections, max_bytes, idle_seconds
        self.lock = threading.Lock()
        self.open: set[socket.socket] = set()
        self.threads: list[threading.Thread] = []
        self.closed = False

    def accept(self) -> None:
        count = 0
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return  # close() shut the listener
            count += 1
            if count > self.max_connections:  # answered here, so that no number of connections starts more threads
                self.serve(client, full=True)
                continue
            thread = threading.Thread(target=self.serve, args=(client,), daemon=True)
            thread.start()
            self.threads.append(thread)

    def hold(self, s: socket.socket) -> None:
        """Keep `s` to be cut at close()."""
        with self.lock:
            if self.closed:
                s.close()
                raise OSError("the proxy is closed")
            s.settimeout(self.idle)
            self.open.add(s)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            for s in (self.listener, *self.open):
                with contextlib.suppress(OSError):
                    s.shutdown(socket.SHUT_RDWR)

    def serve(self, client: socket.socket, full: bool = False) -> None:
        upstream = None
        try:
            self.hold(client)
            head = b""
            while b"\r\n\r\n" not in head and len(head) <= MAX_HEAD:
                if not (chunk := client.recv(4096)):
                    return
                head += chunk
            line, end, rest = head.partition(b"\r\n\r\n")
            if full:
                log.warning("setup proxy: over %d connections, refused", self.max_connections)
                return self.answer(client, "503 Too Many Connections")
            parts = line.split(b"\r\n")[0].decode("latin-1").split(" ")
            target = _TARGET.fullmatch(parts[1]) if end and len(parts) == 3 and parts[0] == "CONNECT" else None
            if not target:
                log.info("setup proxy: refused a request that is not CONNECT to port 443")
                return self.answer(client, "403 Forbidden")
            host = target[1].lower()
            listed = netpolicy.listed(host, self.hosts)
            addresses = asyncio.run(netpolicy.addresses(host, self.accepted, self.resolve)) if listed else []
            if not addresses:
                return self.refuse(client, host, listed)
            for address in addresses:
                try:
                    upstream = self.connect((address, 443))
                    break
                except OSError:
                    continue
            if upstream is None:
                log.info("setup proxy: cannot reach %s", host)
                return self.answer(client, "502 Bad Gateway")
            self.hold(upstream)
            log.info("setup proxy: let out %s", host)
            self.answer(client, "200 Connection established")
            self.tunnel(client, upstream, rest)
        except OSError:
            pass  # either side went away, or was quiet too long
        finally:
            for s in (client, upstream):
                if s is not None:
                    with self.lock:
                        self.open.discard(s)
                    s.close()

    def answer(self, client: socket.socket, status: str, text: str = "") -> None:
        client.sendall(f"HTTP/1.1 {status}\r\n\r\n{text}".encode())

    def refuse(self, client: socket.socket, host: str, listed: bool) -> None:
        log.info("setup proxy: refused %s", host)
        text = netpolicy.refusal_text(host, listed, self.accepted)
        with self.lock:
            if text not in self.refusals:
                self.refusals.append(text)
        self.answer(client, "403 Forbidden", text)

    def forward(self, to: socket.socket, data: bytes) -> bool:
        """Send what the byte limit still allows; False once it is used up."""
        with self.lock:
            data, over = data[:self.left], len(data) > self.left
            self.left -= len(data)
        to.sendall(data)
        if over:
            log.warning("setup proxy: the byte limit is used up")
        return not over

    def tunnel(self, client: socket.socket, upstream: socket.socket, first: bytes) -> None:
        other = {client: upstream, upstream: client}
        if first and not self.forward(upstream, first):
            return
        while ready := select.select(list(other), [], [], self.idle)[0]:
            for s in ready:
                data = s.recv(65536)
                if not data or not self.forward(other[s], data):
                    return


@contextlib.contextmanager
def serving(hosts: Sequence[str] | None, *, refusals: list[str] | None = None,
            resolve: netpolicy.Resolve | None = None, connect: Connect = _connect,
            max_connections: int = MAX_CONNECTIONS, max_bytes: int = MAX_BYTES,
            idle_seconds: float = IDLE_SECONDS) -> Iterator[str]:
    """Run a proxy for `hosts`, the list a person accepted (None: the built-in one), and yield the path of its socket,
    in a new folder only this user can enter. Each refusal of a host is added to `refusals` as a line of text. On the
    way out every connection is cut and the folder is deleted. OSError when it cannot start."""
    folder = tempfile.mkdtemp(prefix="moshpit-net-")
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            path = os.path.join(folder, "proxy")
            listener.bind(path)
            listener.listen(64)
            proxy = _Proxy(listener, hosts, [] if refusals is None else refusals, resolve, connect, max_connections,
                           max_bytes, idle_seconds)
            acceptor = threading.Thread(target=proxy.accept, daemon=True)
            acceptor.start()
            try:
                yield path
            finally:
                proxy.close()
                acceptor.join(5)
                for thread in proxy.threads:
                    thread.join(5)  # a lookup in flight ends by itself; it can open nothing after close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
