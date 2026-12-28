"""Run `moshpit serve --phone` for real, on a network that only this script sees.

The script starts itself again in a network namespace of its own (bwrap). There the loopback interface gets the address
of a home network and is the default route, so nothing listens on the real network. It prints what it saw as JSON.
Usage: python tests/own_network.py FOLDER ADDRESS|none"""

import fcntl
import http.server
import json
import os
import pty
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.waiting import until

ADDRESS, NEIGHBOUR = "192.168.77.5", "192.168.78.6"
CODE = "abcdefghij-_ABCDEFGHIJ"  # as long as a real one
_MOSHPIT = [sys.executable, "-c", "import moshpit; moshpit.main()"]
_SIOCADDRT, _SIOCSIFADDR = 0x890B, 0x8916


def _sockaddr(ip: str) -> bytes:
    return struct.pack("=HH4s8x", socket.AF_INET, 0, socket.inet_aton(ip))


def _give(ip: str, alias: int) -> None:
    """The alias has this address and no other. On the loopback interface that is its whole network, x.x.x.0/24."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        fcntl.ioctl(s, _SIOCSIFADDR, struct.pack("16s16s8x", f"lo:{alias}".encode(), _sockaddr(ip)))


def _route_through(ip: str) -> None:
    """`ip` is where connections leave from: the default route goes to a neighbour in its network."""
    gateway = ip.rpartition(".")[0] + ".1"
    route = struct.pack("@L16s16s16sHhLPhPLLH", 0, _sockaddr("0.0.0.0"), _sockaddr(gateway), _sockaddr("0.0.0.0"),
                        3, 0, 0, 0, 0, 0, 0, 0, 0)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        fcntl.ioctl(s, _SIOCADDRT, route)


def _http(url: str, method: str = "GET", body: dict | None = None, **headers: str) -> tuple[int, str, str]:
    """(status, body, cookie); status 0 when nothing listens there."""
    data = None if body is None else json.dumps(body).encode()
    named = {k.replace("_", "-"): v for k, v in headers.items()} | ({"Content-Type": "application/json"} if data else {})
    request = urllib.request.Request(url, data=data, method=method, headers=named)
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=20) as r:
            return r.status, r.read().decode(), (r.headers.get("Set-Cookie") or "").partition(";")[0]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), ""
    except urllib.error.URLError:
        return 0, "", ""


class _Stranger(http.server.BaseHTTPRequestHandler):
    """Another program on moshpit's port."""

    said = (200, b"[]")

    def do_POST(self) -> None:
        self.send_response(self.said[0])
        self.end_headers()
        self.wfile.write(self.said[1])

    def log_message(self, *args: object) -> None:
        pass


class Script:
    def __init__(self, folder: Path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.db, self.folder = folder / "data" / "m.db", folder
        self.computer, self.phone = f"http://127.0.0.1:{self.port}", f"http://{ADDRESS}:{self.port}"

    def serve(self, *more: str) -> subprocess.Popen:
        return subprocess.Popen([*_MOSHPIT, "serve", "--db", str(self.db), "--port", str(self.port), *more],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=self.folder)

    def started(self, *more: str) -> subprocess.Popen:
        server = self.serve(*more)
        until(lambda: _http(self.computer + "/v1/health")[0] == 200 or server.poll() is not None, "moshpit answered", 60)
        if server.poll() is not None:
            raise SystemExit(server.stdout.read())
        return server

    def refused(self, *more: str) -> list:
        out, _ = (server := self.serve(*more)).communicate(timeout=60)
        return [server.returncode, out]

    def stop(self, server: subprocess.Popen) -> str:
        server.send_signal(signal.SIGINT)
        return server.communicate(timeout=60)[0]

    def phone_command(self) -> list:
        """`moshpit phone` in a terminal: (exit code, what it printed)."""
        ours, theirs = pty.openpty()
        env = os.environ | {"http_proxy": "http://127.0.0.1:1"}  # nothing is there: the command asks this computer directly
        p = subprocess.Popen([*_MOSHPIT, "phone", "--db", str(self.db)], stdin=theirs, stdout=theirs, stderr=theirs, env=env)
        os.close(theirs)
        said = b""
        while True:
            try:
                part = os.read(ours, 4096)
            except OSError:  # the terminal closed with the command
                break
            if not part:
                break
            said += part
        os.close(ours)
        return [p.wait(60), said.decode()]

    def phone_command_beside(self, status: int, body: bytes) -> list:
        _Stranger.said = (status, body)
        with http.server.ThreadingHTTPServer(("127.0.0.1", self.port), _Stranger) as other:
            threading.Thread(target=other.serve_forever, daemon=True).start()
            try:
                return self.phone_command()
            finally:
                other.shutdown()


def with_a_network(s: Script) -> dict:
    seen: dict = {"port": s.port, "phone command before": s.phone_command()}
    server = s.started("--phone")
    own = {"Origin": s.computer}
    seen["computer"] = _http(s.computer + "/v1/projects")[0]
    seen["computer, forwarded headers"] = _http(s.computer + "/v1/projects", **own, X_Forwarded_Proto="https")[0]
    seen["computer, network host"] = _http(s.computer + "/v1/projects", Host=f"{ADDRESS}:{s.port}")
    seen["phone side"] = _http(s.phone + "/v1/projects")[0]
    seen["phone side, forged"] = _http(s.phone + "/v1/projects", Host=f"127.0.0.1:{s.port}", X_Forwarded_For="127.0.0.1",
                                       Sec_Fetch_Site="none")[0]
    seen["another address"] = _http(f"http://{NEIGHBOUR}:{s.port}/v1/health")[0]
    seen["address"] = json.loads(_http(s.computer + "/v1/phones", **own)[1])["address"]
    seen["phone command"] = s.phone_command()
    code = re.search(r"#/phone/([\w-]+)", seen["phone command"][1])
    status, _, cookie = _http(s.phone + "/v1/phone/sign-in", "POST", {"code": code[1] if code else "", "name": "Pixel"},
                              Origin=s.phone)
    seen["sign-in"], seen["signed in"] = status, _http(s.phone + "/v1/projects", Cookie=cookie)[0]
    seen["output"] = s.stop(server)
    seen["phone command after"] = s.phone_command()
    server = s.started("--phone", ADDRESS)
    seen["signed in after a restart"] = _http(s.phone + "/v1/projects", Cookie=cookie)[0]
    server.kill()  # a crash: the address stays saved
    server.wait()
    seen["phone command after a crash"] = s.phone_command()
    ours, soon = f"{s.computer}/#/phone/{CODE}", int(time.time()) + 200  # noqa: TID251  the command reads the real clock
    answers = {"no object": b"[]", "no JSON": b"<p>hello"} | {name: json.dumps({"link": link, "ends_at": end}).encode() for name, link, end in (
        ("control characters", ours + "\x1b[2J", soon), ("a line after it", ours + "\n", soon), ("half an address", "http://[", soon),
        ("a long code", ours + "a" * 5000, soon), ("a short code", ours[:-1], soon), ("no link", "", soon), ("a script", f"javascript://127.0.0.1:{s.port}/#/phone/{CODE}", soon),
        ("another port", f"http://127.0.0.1:{s.port + 1}/#/phone/{CODE}", soon), ("no number", f"http://999.1.1.1:{s.port}/#/phone/{CODE}", soon),
        ("far away", ours, 10 ** 30), ("over", ours, 1), ("no time", ours, None), ("a true", ours, True))}
    seen["another program"] = {name: s.phone_command_beside(201, body) for name, body in answers.items()}
    seen["another status"] = s.phone_command_beside(500, b"")
    real, s.db = s.db, s.folder / "broken.db"
    s.db.write_text("this is no database, only some text")
    seen["no database"], s.db = s.phone_command(), real
    server = s.started()
    seen["plain, phone side"] = _http(s.phone + "/v1/health")[0]
    seen["plain, forwarded headers"] = _http(s.computer + "/v1/projects", **own, X_Forwarded_Proto="https")[0]
    seen["plain, address"] = json.loads(_http(s.computer + "/v1/phones", **own)[1])["address"]
    seen["plain, phone command"] = s.phone_command()
    seen["port in use"] = s.refused("--phone")
    s.stop(server)
    seen["not ours"] = s.refused("--phone", "10.1.2.3")
    server = s.started("--phone", ADDRESS)
    _give("192.168.79.9", 1)  # the computer gets another address while moshpit runs
    seen["phone command, address gone"] = s.phone_command()
    s.stop(server)
    return seen


def main() -> None:
    folder, address = Path(sys.argv[1]), sys.argv[2]
    if len(sys.argv) == 3:
        os.execvp("bwrap", ["bwrap", "--unshare-user", "--unshare-net", "--uid", "0", "--gid", "0", "--cap-add",
                            "CAP_NET_ADMIN", "--die-with-parent", "--dev-bind", "/", "/", sys.executable, *sys.argv, "inside"])
    script = Script(folder)
    if address != "none":
        _give(address, 1)
        _give(NEIGHBOUR, 2)
        _route_through(address)
    seen = with_a_network(script) if address == ADDRESS else {"refused": script.refused("--phone")}
    print(json.dumps(seen))


if __name__ == "__main__":
    main()
