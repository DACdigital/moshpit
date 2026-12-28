"""The one Host and Origin check in front of every route: HTTP, websocket, the event stream, the built UI and /mcp.

moshpit is opened by `localhost` or an IP address, never by a name, so a page that reaches it under its own domain
name is refused. On the computer's own address there is no login: whoever can reach the port and sends none of these
browser headers is answered, if the Host is a loopback one too: a request for another address came through a forward
or a proxy. On any other address the phone gate (phone_gate.py) asks for a sign-in. Routes that open
a window or store a command also keep their stricter guard (`fs_routes.refuse_unless_operator_ui`), and /mcp its token.
"""

import ipaddress
import re

from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from moshpit.phone_gate import on_computer

# host[:port], an IPv6 address in brackets
_AUTHORITY = re.compile(r"(?P<host>\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?")
_DEFAULT_PORT = {"http": 80, "https": 443}


def _authority(value: str, scheme: str) -> tuple[str, int] | None:
    """(host, port) of a Host header value that names localhost or an IP address, else None."""
    m = _AUTHORITY.fullmatch(value)
    if not m:
        return None
    host, port = m["host"].lower(), int(m["port"] or _DEFAULT_PORT[scheme])
    try:
        if host.startswith("["):
            host = str(ipaddress.IPv6Address(host[1:-1]))
        elif host != "localhost":
            host = str(ipaddress.IPv4Address(host))
    except ValueError:
        return None
    return (host, port) if 0 < port < 65536 else None


def _refusal(scope: Scope) -> tuple[str, str] | None:
    """(code, message) of the refusal, or None to serve the request."""
    seen: dict[bytes, list[str]] = {}
    for name, value in scope["headers"]:
        seen.setdefault(name, []).append(value.decode("latin-1"))  # ASGI gives names in lower case
    scheme: str = scope.get("scheme", "http")
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    hosts = seen.get(b"host", [])
    own = _authority(hosts[0], scheme) if len(hosts) == 1 else None
    if own is None:
        return "FOREIGN_HOST", "open moshpit by its IP address or localhost"
    if on_computer(scope) and not (own[0] == "localhost" or ipaddress.ip_address(own[0]).is_loopback):
        # it came through a forward or a proxy on this computer, which would skip the phone's sign-in
        return "FOREIGN_HOST", ("on this computer open moshpit as 127.0.0.1 or localhost. "
                                "To use it on a phone, start `moshpit serve --phone` and choose Phones")
    foreign = "FOREIGN_ORIGIN", "this request must come from the moshpit UI"
    origins, sites = seen.get(b"origin", []), seen.get(b"sec-fetch-site", [])
    if len(origins) > 1 or len(sites) > 1:
        return foreign
    if origins:
        sent_scheme, _, rest = origins[0].partition("://")
        if sent_scheme != scheme or _authority(rest, scheme) != own:
            return foreign
    if sites and sites[0] not in ("same-origin", "none"):
        link = (scope.get("method") == "GET" and seen.get(b"sec-fetch-mode") == ["navigate"]
                and seen.get(b"sec-fetch-dest") == ["document"])
        if not link:
            return foreign
    return None


def _with_frame_options(send: Send) -> Send:
    """Answers are sent with X-Frame-Options: SAMEORIGIN."""

    async def sender(message: Message) -> None:
        if message["type"] == "http.response.start":
            MutableHeaders(scope=message)["x-frame-options"] = "SAMEORIGIN"
        await send(message)

    return sender


class HostOriginGuard:
    """ASGI middleware, so it stands before the router, every mount and every route added later."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            send = _with_frame_options(send)
        refused = _refusal(scope) if scope["type"] in ("http", "websocket") else None
        if refused is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})  # before accept: the handshake gets a 403
        else:
            code, message = refused
            body = {"error": {"code": code, "message": message, "details": []}}
            await JSONResponse(body, status_code=403)(scope, receive, send)
