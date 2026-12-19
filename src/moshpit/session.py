"""The human session: a token file, a one-time login URL, an HttpOnly cookie, and a gate in front of every route.

Every route is one of three classes (see route_class): `human` (the session token, as the cookie or as a Bearer
header), `mcp` (the control MCP, which has its own bearer token) and `public` (the static UI and `GET /v1/session`).
Anything not classed `mcp` or `public` is `human`: a new route is protected unless this file says otherwise.
Agents never get the token: it is on every agent's deny-read list and hidden in the project-command sandbox.
"""

import hmac
import os
import secrets
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote

from starlette.responses import JSONResponse, Response

TOKEN_FILE = "session.token"
COOKIE = "moshpit_session"
LOGIN_TTL_S = 600
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
READ_METHODS = ("GET", "HEAD", "OPTIONS")
HUMAN, MCP, PUBLIC = "human", "mcp", "public"


def route_class(method: str, path: str, api_route: bool = False) -> str:
    """The class of a request: `mcp`, `public` or `human`. Public is only the probe and the static UI (a GET of a
    path outside /v1 and /mcp that no API route serves); anything else is human, so it is refused without a session.
    `api_route` says that an API route (not the UI mount) answers this path: a route added outside /v1 is then
    human, not a static file."""
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP
    if path == "/v1/session" and method in ("GET", "HEAD"):
        return PUBLIC
    if path == "/v1" or path.startswith("/v1/"):
        return HUMAN
    return PUBLIC if method in ("GET", "HEAD") and not api_route else HUMAN


def _write_token(path: Path, token: str) -> None:
    """A new file with mode 0600 replaces the old one: the mode never depends on an earlier file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.replace(tmp, path)


class Session:
    """The session token of this start, and the one-time login codes."""

    def __init__(self, data_dir: Path | str):
        self.path = Path(data_dir) / TOKEN_FILE
        self.token = secrets.token_urlsafe(32)  # rotated on every start
        _write_token(self.path, self.token)
        self._codes: dict[str, float] = {}

    def now(self) -> float:
        return time.monotonic()

    def new_login_url(self, base: str) -> str:
        """A URL that logs in once, within ten minutes. The code is not the session token."""
        self._codes = {c: t for c, t in self._codes.items() if t > self.now()}
        code = secrets.token_urlsafe(24)
        self._codes[code] = self.now() + LOGIN_TTL_S
        return f"{base.rstrip('/')}/v1/session?login={quote(code)}"

    def redeem(self, code: str) -> bool:
        """True once per valid, unexpired code."""
        probe, hit = code.encode(), None
        for stored, expires in list(self._codes.items()):  # every stored code, no early exit: no timing leak
            if hmac.compare_digest(stored.encode(), probe):
                hit = (stored, expires)
        if hit is None:
            return False
        del self._codes[hit[0]]
        return hit[1] > self.now()

    def token_ok(self, value: str | None) -> bool:
        return value is not None and hmac.compare_digest(value.encode(), self.token.encode())

    def authenticated(self, headers: dict[str, str]) -> str | None:
        """"bearer", "cookie" or None, from lower-cased request headers."""
        auth = headers.get("authorization", "")
        if auth.startswith("Bearer ") and self.token_ok(auth[7:].strip()):
            return "bearer"
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(headers.get("cookie", ""))
        except Exception:
            return None
        morsel = jar.get(COOKIE)
        return "cookie" if morsel and self.token_ok(morsel.value) else None

    def cookie_header(self) -> str:
        return f"{COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict"


def _error(status: int, code: str, message: str) -> Response:
    return JSONResponse({"error": {"code": code, "message": message, "details": []}}, status_code=status)


def _host_of(headers: dict[str, str]) -> str:
    host = headers.get("host", "")
    return host.rsplit(":", 1)[0] if not host.endswith("]") else host


class SessionGate:
    """ASGI middleware: the session token on every `human` request, the Host and Origin checks, and nothing for
    `mcp` and `public`. It is not BaseHTTPMiddleware, so event streams are not buffered."""

    def __init__(self, app, session: Session, router=None):
        self.app, self.session, self.router = app, session, router

    def _api_route(self, scope) -> bool:
        """True when a route that is not the UI mount answers this path (any method)."""
        from starlette.routing import Match, Mount
        for r in getattr(self.router, "routes", ()):
            if isinstance(r, Mount):
                continue
            try:
                if r.matches(scope)[0] != Match.NONE:
                    return True
            except Exception:  # a route that cannot say: treat it as an API route (default deny)
                return True
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        method = scope.get("method", "GET")
        cls = route_class(method, scope["path"], self._api_route(scope))
        if cls == MCP:
            return await self.app(scope, receive, send)  # its own bearer token
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        denied = self._deny(cls, method, headers) if scope["type"] == "http" else _error(403, "FORBIDDEN", "no")
        if denied is None:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        return await denied(scope, receive, send)

    def _deny(self, cls: str, method: str, headers: dict[str, str]) -> Response | None:
        # DNS rebinding: a page on another name that resolves to 127.0.0.1 must not reach the API.
        if _host_of(headers) not in LOOPBACK_HOSTS:
            return _error(403, "FOREIGN_HOST", "moshpit answers on its loopback address only")
        if cls == PUBLIC:
            return None
        how = self.session.authenticated(headers)
        if not how:
            return _error(401, "SESSION_REQUIRED",
                          "sign in: open the login URL that `moshpit serve` printed (or run `moshpit login`)")
        if method not in READ_METHODS:
            origin = headers.get("origin")
            same = f"http://{headers.get('host', '')}"
            if origin is not None and origin != same:
                return _error(403, "FOREIGN_ORIGIN", "this write comes from another origin")
            if origin is None and how == "cookie":
                return _error(403, "FOREIGN_ORIGIN", "a browser write must carry the moshpit Origin")
        return None
