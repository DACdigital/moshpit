"""A loopback HTTP server for one render: it serves the files of one design folder and nothing else.

Chrome gets the mockup from http://127.0.0.1:<port>/ and not from file://, so an agent-written mockup cannot
reach other files on disk (file: URLs from a page on a http origin are blocked) and every response carries the same
CSP the UI sends for mockups. The server binds 127.0.0.1 on an ephemeral port and lives for one render.

A request is served only when its path is plain: one or more segments of letters, digits, `.`, `_` and `-`, none
of them `.` or `..`, with no escape left after one round of decoding. Every parent folder must be a real folder
inside the root (no symlink), and the file is opened by `read_bytes_safe`, which refuses a symlink, a FIFO, a
device or a directory and caps the size. No directory listing exists: a folder is a 404, like a missing file.
"""

import mimetypes
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from moshpit.safe_read import ReadError, read_bytes_safe

# One policy for mockups, for the UI route and for the render: no network, no frames, no access to the origin.
MOCKUP_CSP = ("sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
              "script-src 'unsafe-inline'; img-src data:; font-src data:")
MAX_FILE_BYTES = 16 * 1024 * 1024
REQUEST_TIMEOUT_S = 10
HOST = "127.0.0.1"

_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def is_plain_name(name: str) -> bool:
    return _SEGMENT.fullmatch(name) is not None


class ServerError(Exception):
    pass


def resolve_request(root: Path, target: str) -> Path | None:
    """The file under `root` that a request target names, or None for anything that is not plain."""
    if not target.startswith("/"):  # also refuses the absolute form (http://host/...)
        return None
    path = urlsplit(target).path
    if "%25" in path.lower():  # a double encoding is never an honest name
        return None
    path = unquote(path, errors="strict")
    if "%" in path:
        return None
    parts = path[1:].split("/")
    if not parts or any(not is_plain_name(p) for p in parts):
        return None
    cur = root
    for p in parts[:-1]:  # every parent is a real folder: a link here could lead out of the root
        cur = cur / p
        if cur.is_symlink() or not cur.is_dir():
            return None
    return cur / parts[-1]


class _Handler(BaseHTTPRequestHandler):
    server_version = "moshpit-mockup"
    protocol_version = "HTTP/1.0"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_S)

    def log_message(self, format: str, *args) -> None:  # noqa: A002  (the base class name)
        pass

    def _send(self, status: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8", head: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", MOCKUP_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve(self, head: bool) -> None:
        root: Path = self.server.root  # type: ignore[attr-defined]
        p = resolve_request(root, self.path)
        if p is None:
            return self._send(404, b"not found", head=head)
        try:
            body = read_bytes_safe(p, max_bytes=MAX_FILE_BYTES)
        except ReadError:  # missing, a folder, a link, a FIFO, too big: all the same answer
            return self._send(404, b"not found", head=head)
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self._send(200, body, ctype, head)

    def do_GET(self) -> None:
        self._serve(False)

    def do_HEAD(self) -> None:
        self._serve(True)

    def _refuse(self) -> None:
        self._send(405, b"method not allowed")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    root: Path


@contextmanager
def serve_folder(root: Path) -> Iterator[str]:
    """Serve `root` on a loopback port until the block ends. Yields the base URL (no trailing slash)."""
    try:
        srv = _Server((HOST, 0), _Handler)
    except OSError:
        raise ServerError("the local render server could not start") from None
    srv.root = Path(root)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        yield f"http://{HOST}:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
