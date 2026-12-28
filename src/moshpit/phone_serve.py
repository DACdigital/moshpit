"""`moshpit serve --phone` listens on a second address, for phones; `moshpit phone` makes a sign-in link in a terminal.

One server on two sockets: 127.0.0.1 for the computer, and one address of the home network for signed-in phones
(phone_gate.py). Never on all addresses, and never on one that the internet can reach."""

import http.client
import ipaddress
import json
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import segno
import uvicorn
from fastapi import FastAPI

from moshpit import db, netguard, phones

COMPUTER = "127.0.0.1"
START = "start moshpit with `moshpit serve --phone`"
_HOME_NETWORKS = [ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_LINK = re.compile(r"http://(?P<host>[0-9.]{7,15}):(?P<port>[0-9]{1,5})/#/phone/[A-Za-z0-9_-]{22}")  # as phones.link makes it
_ELSEWHERE = ("192.0.2.1", 9)  # an address for examples: nothing is sent there, the kernel only picks our own


class PhoneServeError(Exception):
    """`message` is for the person who typed the command: our own sentence, never the text of another error."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _own_address() -> str:
    """The address this computer has on the network that its connections leave through."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(_ELSEWHERE)
        except OSError:
            raise PhoneServeError("this computer has no network connection now. "
                                  "Connect it, or name its address: --phone 192.168.1.20") from None
        return s.getsockname()[0]


def choose(given: str) -> str:
    """The address for phones: the one given, or for "" the one of this computer's network."""
    address = given or _own_address()
    try:
        home = any(ipaddress.IPv4Address(address) in n for n in _HOME_NETWORKS)
    except ValueError:
        home = False
    if not home:
        raise PhoneServeError(f"{address} is not an address of a home network (10.x.x.x, 172.16.x.x to 172.31.x.x or "
                              "192.168.x.x). Name one that this computer has: --phone 192.168.1.20")
    return address


def _listener(address: str, port: int) -> socket.socket:
    sock = socket.socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn does: a restart need not wait
        sock.bind((address, port))
        sock.listen()
    except OSError as e:
        sock.close()
        raise PhoneServeError(f"cannot listen on {address} port {port}: {e.strerror}") from None
    return sock


def serve(app: FastAPI, port: int, address: str) -> None:
    """Serve until Ctrl-C, for the computer and for phones on `address`."""
    sockets = [_listener(COMPUTER, port)]
    try:
        sockets.append(_listener(address, port))
        origin = f"http://{address}:{port}"
        app.state.phone_origin = origin
        conn = db.connect(app.state.db_path)
        try:
            phones.save_address(conn, origin)
        finally:
            conn.close()
        print(f"moshpit is at http://{COMPUTER}:{port}. Phones connect to {origin}: choose Phones in moshpit, or run "
              "`moshpit phone`. Only on a network you trust: the connection is not encrypted.", flush=True)
        # proxy_headers: X-Forwarded-* would let a caller change its address and the scheme
        try:
            uvicorn.Server(uvicorn.Config(app, proxy_headers=False)).run(sockets=sockets)
        except KeyboardInterrupt:  # uvicorn has stopped cleanly and passes Ctrl-C on
            pass
    finally:
        for sock in sockets:
            sock.close()


def _host(link: object, port: int) -> str | None:
    """The address in a link of moshpit on this port; None for any other text, which a terminal must not get."""
    m = _LINK.fullmatch(link) if isinstance(link, str) else None
    if m is None or m["port"] != str(port):
        return None
    try:
        return str(ipaddress.IPv4Address(m["host"]))
    except ValueError:
        return None


def _ask_server(port: int) -> tuple[str, str, int]:
    """(link, its address, end time) of a new code from the moshpit that runs on this computer. The server makes it, so the link names the address where
    it listens now; the saved one can be of an earlier start."""
    own = f"http://{COMPUTER}:{port}"
    server = http.client.HTTPConnection(COMPUTER, port, timeout=20)  # it uses no proxy setting
    try:
        server.request("POST", "/v1/phones/code", headers={"Origin": own, "Content-Length": "0"})
        answer = server.getresponse()
        status, body = answer.status, answer.read()
    except (OSError, http.client.HTTPException):
        status, body = 409, b""
    finally:
        server.close()
    if status == 409:  # PHONES_OFF
        raise PhoneServeError(f"phones cannot connect: moshpit does not run, or not for phones. {START.capitalize()}")
    if status != 201:
        raise PhoneServeError(f"moshpit at {own} did not make a link (HTTP {status})")
    try:
        made = json.loads(body)
    except ValueError:
        made = None
    link, ends_at = (made.get("link"), made.get("ends_at")) if isinstance(made, dict) else (None, None)
    host = _host(link, port)
    now = int(time.time())
    if host is None or not isinstance(ends_at, int) or not now < ends_at <= now + 3600:
        raise PhoneServeError(f"another program answers at {own}. {START.capitalize()}")
    return str(link), host, ends_at


def show_link(db_path: Path) -> None:
    """`moshpit phone`: print the link, its QR code and when it ends. In a terminal only: a link in a log or a file could
    be read by others."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise PhoneServeError("this command needs a terminal: the link it prints signs a phone in")
    saved = None
    if db_path.is_file():
        conn = db.connect(db_path)
        try:
            saved = phones.address(conn)
        finally:
            conn.close()
    port = urlsplit(saved).port if saved else None
    if port is None:
        raise PhoneServeError(f"phones cannot connect: {START}")
    link, host, ends_at = _ask_server(port)
    if not netguard.written_as_own(host):  # it can belong to another device now, and the link would send the phone there
        raise PhoneServeError(f"this computer no longer has the address {host}. Stop moshpit, then {START}")
    segno.make(link, error="m", micro=False).terminal(compact=True)
    print(f"\n{link}\n\nPoint the phone's camera at the code, or open the link on the phone. "
          f"Works once, until {time.strftime('%H:%M', time.localtime(ends_at))}.\n"
          "Only on a network you trust: the connection is not encrypted.")
