"""Who may use the address that phones connect to: only a signed-in phone.

A request came in on the computer's own side when its socket has a loopback address. The server reads that address
from the kernel (`scope["server"]`), so no header can change it. Every other address, or none, is the phones' side.
There, without a sign-in, only the page itself and the sign-in answer; the rest is 401, also a route added later.

A signed-in phone sends its cookie. A write also needs the write key and an Origin (HostOriginGuard, which stands
before this gate, compares it with the Host). A read cannot have the key: the event stream and pictures send no
headers of ours."""

import ipaddress
import re
import sqlite3
import time

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request, cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from moshpit import db, phones

SIGN_IN = "/v1/phone/sign-in"
KEY_HEADER = "x-moshpit-phone-key"
_PAGE = re.compile(r"/|/index\.html|/(assets|fonts)/.*", re.DOTALL)  # the built page, which holds no data
_SMALL = re.compile(r"[0-9]{1,3}")  # Content-Length of a sign-in, in bytes: a code and a name
_PHONE = "moshpit_phone"  # the scope key of the signed-in phone


class _Refused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class _Ended(Exception):
    """The phone was ended while an answer was being sent."""


def on_computer(scope: Scope) -> bool:
    """True when the request came in on a loopback address, which only programs on this computer can reach."""
    try:
        return ipaddress.ip_address(scope["server"][0]).is_loopback
    except (KeyError, TypeError, ValueError):  # no address, or the path of a socket file
        return False


def signed_in(request: Request) -> phones.Phone | None:
    """The phone that sent the request; None on the computer and for the sign-in."""
    return request.scope.get(_PHONE)


def cookie_name(scope: Scope) -> str:
    """With the port: a browser sends a cookie to every port, so two servers on one computer need two names."""
    return f"moshpit_phone_{(scope.get('server') or ('', 0))[1]}"


class PhoneGate:
    """ASGI middleware, so it stands before the router and every mount, behind HostOriginGuard."""

    def __init__(self, app: ASGIApp, db_path: str) -> None:
        self.app, self.db_path = app, db_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or on_computer(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":  # moshpit has none, and a handshake cannot carry the write key
            await send({"type": "websocket.close", "code": 1008})
            return
        cookie = cookie_parser(Headers(scope=scope).get("cookie", "")).get(cookie_name(scope), "")
        try:
            phone = await run_in_threadpool(self._admit, scope, cookie)
        except _Refused as e:
            body = {"error": {"code": e.code, "message": e.message, "details": []}}
            await JSONResponse(body, status_code=e.status)(scope, receive, send)
            return
        if phone is None:
            await self.app(scope, receive, send)
            return
        scope[_PHONE] = phone
        try:
            await self.app(scope, receive, self._while_signed_in(send, cookie))
        except _Ended:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    def _admit(self, scope: Scope, cookie: str) -> phones.Phone | None:
        """The signed-in phone, None for what needs no sign-in, or _Refused."""
        method, path, headers = scope["method"], scope["path"], Headers(scope=scope)
        write = method not in ("GET", "HEAD")
        if write and "origin" not in headers:
            raise _Refused(403, "FOREIGN_ORIGIN", "this request must come from the moshpit UI")
        if method == "POST" and path == SIGN_IN:
            # chunks would win over the length, and anyone on the network can send this
            if "transfer-encoding" in headers or not _SMALL.fullmatch(headers.get("content-length", "")):
                raise _Refused(413, "PHONE_SIGN_IN_TOO_LARGE", "a sign-in holds a code and a name only")
            return None
        if not write and _PAGE.fullmatch(path):
            return None
        at = int(time.time())
        conn = db.connect(self.db_path)
        try:
            phone = phones.check(conn, cookie, at)
            if phone is None or (write and not phone.has_key(headers.get(KEY_HEADER, ""))):
                raise _Refused(401, "PHONE_NOT_SIGNED_IN", "this phone is not signed in")
            phones.used(conn, phone, at)
        finally:
            conn.close()
        if path == "/mcp" or path.startswith("/mcp/"):
            raise _Refused(404, "HTTP_404", "Not Found")  # for programs on the computer
        return phone

    def _ended(self, cookie: str) -> bool:
        conn: sqlite3.Connection = db.connect(self.db_path)
        try:
            return phones.check(conn, cookie, int(time.time())) is None
        finally:
            conn.close()

    def _while_signed_in(self, send: Send, cookie: str) -> Send:
        """An event stream stays open for hours, so the sign-in is checked again before each part of it."""
        stream = False

        async def sender(message: Message) -> None:
            nonlocal stream
            if message["type"] == "http.response.start":
                stream = Headers(raw=message["headers"]).get("content-type", "").startswith("text/event-stream")
            elif stream and await run_in_threadpool(self._ended, cookie):
                raise _Ended
            await send(message)

        return sender
