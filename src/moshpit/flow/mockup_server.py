"""A loopback HTTP server for one render: it serves one set of bytes at one path and nothing else.

Chrome gets the mockup from http://mockup.invalid/<name>, not from file://. Chrome maps that one host name to this
server's port and every other host name or address to nothing (see render.py), so the page can reach no other
server and no file. The server binds 127.0.0.1 on an ephemeral port and lives for one render.

The bytes are read once by the caller, from a checked descriptor, and handed in: the server never opens a path. A
request is answered only when its target is exactly `/<name>` and its Host header is exactly `mockup.invalid`; every
other request (another path, an encoded one, another Host, any method but GET and HEAD) gets a 404, a 405 or a 501.
Every answer, errors included, carries the mockup CSP: it is set in `end_headers`, which `send_error` also calls.
"""

import contextlib
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The policy of the render: no network, no frames, no access to the origin.
MOCKUP_CSP = ("sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
              "script-src 'unsafe-inline'; img-src data:; font-src data:")
# The policy of the UI route, where a person opens a mockup: the same, and no script runs.
PAGE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"
REQUEST_TIMEOUT_S = 10
HOST = "127.0.0.1"
MOCKUP_HOST = "mockup.invalid"
LISTENER_NAME = "moshpit-mockup-listener"

_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def is_plain_name(name: str) -> bool:
    return _SEGMENT.fullmatch(name) is not None


class ServerError(Exception):
    pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "moshpit-mockup"
    protocol_version = "HTTP/1.0"
    # A line that does not parse is answered as HTTP/0.9 by default: a bare body, no headers, so no policy. Name
    # a version, and every error answer has a status line and headers.
    default_request_version = "HTTP/1.0"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_S)

    def log_message(self, format: str, *args) -> None:  # noqa: A002  (the base class name)
        pass

    def end_headers(self) -> None:
        # The one place every answer passes, send_error's too: the policy cannot be forgotten on an error path.
        self.send_header("Content-Security-Policy", MOCKUP_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send(self, status: int, body: bytes, ctype: str, head: bool) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve(self, head: bool) -> None:
        host = (self.headers.get("Host") or "").lower()
        if host != MOCKUP_HOST or self.path != f"/{self.server.name}":  # type: ignore[attr-defined]
            return self._send(404, b"not found", "text/plain; charset=utf-8", head)
        self._send(200, self.server.body, "text/html; charset=utf-8", head)  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        self._serve(False)

    def do_HEAD(self) -> None:
        self._serve(True)

    def _refuse(self) -> None:
        self._send(405, b"method not allowed", "text/plain; charset=utf-8", False)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse


class _Server(ThreadingHTTPServer):
    # Handler threads are not daemons: server_close() joins them, so none can answer after the block.
    daemon_threads = False
    name: str
    body: bytes

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._open: set[socket.socket] = set()
        self._open_lock = threading.Lock()

    def get_request(self):
        conn, addr = super().get_request()
        with self._open_lock:
            self._open.add(conn)
        return conn, addr

    def shutdown_request(self, request) -> None:
        with self._open_lock:
            self._open.discard(request)
        super().shutdown_request(request)

    def drop_connections(self) -> None:
        """End every connection that is still open, so a handler that waits for a slow or silent client wakes at
        once and returns. Called after the listener stopped: no new connection can come."""
        with self._open_lock:
            conns = list(self._open)
        for c in conns:
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)

    def handle_error(self, request, client_address) -> None:  # nothing reaches stderr, not even a traceback
        pass


@contextmanager
def serve_one(name: str, body: bytes) -> Iterator[int]:
    """Serve `body` at `/<name>` on a loopback port until the block ends. Yields the port.

    When the block ends: shutdown() stops the listener, every connection still open is shut down (a handler that
    waits on a slow or silent client wakes at once), server_close() closes the socket and joins every handler
    thread, then the listener thread is joined. After that no thread of this server runs, so none can answer."""
    try:
        srv = _Server((HOST, 0), _Handler)
    except OSError:
        raise ServerError("the local render server could not start") from None
    srv.name, srv.body = name, body
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True, name=LISTENER_NAME)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.drop_connections()
        srv.server_close()
        t.join(timeout=5)
