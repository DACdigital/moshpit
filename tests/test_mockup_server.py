"""One render: the server answers one request and nothing else, Chrome reaches no other server, and the mockup
comes only from a path that moshpit's own code names."""

import contextlib
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest
import yaml

from moshpit import db
from moshpit.flow import design, render
from moshpit.flow.mockup_server import LISTENER_NAME, MOCKUP_CSP, MOCKUP_HOST, ServerError, serve_one
from moshpit.gates.errors import GateError
from tests.conftest import bind_rw, init_repo
from tests.waiting import until

pytestmark = pytest.mark.usefixtures("real_toolchain")  # the render runs its python driver in the real sandbox
NEEDS_CHROME = pytest.mark.skipif(render.find_chrome() is None, reason="no Chrome or Chromium")
FOLDER = (".moshpit", "design", "v1")
CANARY = (255, 0, 255)  # magenta: no other colour on these pages
MAGENTA_PAGE = '<body style="margin:0;background:#ff00ff"><div style="height:100vh;background:#ff00ff"></div>'


# The server ---------------------------------------------------------------------------------

def raw(port: int, request: bytes) -> tuple[int, bytes, str]:
    """A request exactly as given (urllib and Chrome would tidy a `..` or a long line away). A server may close
    while the client still sends, so a reset after some bytes is not an error here."""
    data = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        with contextlib.suppress(ConnectionError):
            s.sendall(request)
        with contextlib.suppress(ConnectionError):
            while chunk := s.recv(65536):
                data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), body, head.decode("latin-1")


def request(method: str, target: str, host: str | None, port: int) -> bytes:
    lines = [f"{method} {target} HTTP/1.0"]
    if host is not None:
        lines.append(f"Host: {host.format(port=port)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


OK = MOCKUP_HOST


@pytest.mark.parametrize(("method", "target", "host", "status"), [
    # another path, or the same one written another way: 404 (the target is compared as it came, never decoded)
    ("GET", "/", OK, 404), ("GET", "/other.html", OK, 404), ("GET", "/m.html/", OK, 404), 
    ("GET", "/m.html?x=1", OK, 404), ("GET", "/m.html#f", OK, 404), ("GET", "/%6d.html", OK, 404),
    ("GET", "/../m.html", OK, 404), ("GET", "/%2e%2e/m.html", OK, 404), ("GET", "/..%2fm.html", OK, 404),
    ("GET", "/%252e%252e/m.html", OK, 404), ("GET", "/m.html%00.png", OK, 404), ("GET", "/etc/hostname", OK, 404),
    ("GET", "/sub/b.css", OK, 404), ("GET", "file:///etc/hostname", OK, 404), ("GET", "m.html", OK, 404),
    ("GET", "http://mockup.invalid/m.html", OK, 404),
    # bytes that do not decode: still a plain 404, no traceback
    ("GET", "/%FF.html", OK, 404), ("GET", "/%C0%AE%C0%AE/m.html", OK, 404), ("GET", "/%FF%FE", OK, 404),
    ("GET", "/\xff.html", OK, 404),
    # another Host: the page asked for another server
    ("GET", "/m.html", "127.0.0.1:{port}", 404), ("GET", "/m.html", "mockup.invalid:{port}", 404),
    ("GET", "/m.html", "localhost:{port}", 404), ("GET", "/m.html", "evil.example", 404), ("GET", "/m.html", "", 404),
    ("GET", "/m.html", None, 404), ("HEAD", "/m.html", "evil.example", 404),
    # methods and malformed requests: the base class answers them, and the answer carries the policy
    ("TRACE", "/m.html", OK, 501), ("CONNECT", "mockup.invalid:80", OK, 501), ("PROPFIND", "/m.html", OK, 501),
    ("POST", "/m.html", OK, 405), ("PUT", "/m.html", OK, 405), ("DELETE", "/m.html", OK, 405),
    ("GET", "/" + "a" * 70_000, OK, 414), ("GET", "/m.html HTTP/1.0 extra", OK, 400),
])
def test_every_answer_but_the_one_page_is_an_error_with_the_policy_and_no_traceback(method, target, host, status, capfd):
    with serve_one("m.html", b"<p>mockup</p>") as port:
        code, body, head = raw(port, request(method, target, host, port))
    assert code == status and b"mockup" not in body
    assert f"Content-Security-Policy: {MOCKUP_CSP}" in head and "nosniff" in head
    assert capfd.readouterr().err == ""  # no traceback, no log line


@pytest.mark.parametrize(("line", "status"), [
    (b"GET /m.html HTTP/9.9\r\nHost: mockup.invalid\r\n\r\n", 505), (b"\x00\xff\r\n\r\n", 400),
    (b"GET\r\n\r\n", 400), (b"GET a b c d\r\n\r\n", 400),
    (b"GET /m.html HTTP/1.0\r\n" + b"X: " + b"a" * 70_000 + b"\r\n\r\n", 431),
])
def test_a_line_that_does_not_parse_still_gets_a_status_and_the_policy(line, status, capfd):
    with serve_one("m.html", b"x") as port:
        code, body, head = raw(port, line)
    assert code == status and MOCKUP_CSP in head and b"x" != body
    assert capfd.readouterr().err == ""


def test_the_one_page_is_served_with_the_policy_and_head_has_no_body():
    with serve_one("m.html", b"<p>mockup</p>") as port:
        code, body, head = raw(port, request("GET", "/m.html", OK, port))
        assert code == 200 and body == b"<p>mockup</p>"
        assert f"Content-Security-Policy: {MOCKUP_CSP}" in head and "nosniff" in head
        assert "text/html" in head
        code, body, _ = raw(port, request("HEAD", "/m.html", "MOCKUP.INVALID", port))  # a host name has no case
        assert code == 200 and body == b""


def test_the_server_binds_loopback_only_and_stops_after_the_block():
    with serve_one("m.html", b"x") as port:
        assert port > 0
        assert raw(port, request("GET", "/m.html", OK, port))[0] == 200
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()


def alive_server_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name == LISTENER_NAME or "process_request_thread" in t.name]


def test_after_the_block_the_listener_and_every_handler_thread_have_ended():
    with serve_one("m.html", b"x") as port:
        for _ in range(3):
            raw(port, request("GET", "/m.html", OK, port))
    assert alive_server_threads() == []


def test_a_handler_stuck_on_a_slow_client_is_ended_with_the_block(capfd):
    """The client asks for a big page and never reads it: the handler blocks in its write. Leaving the block must
    not wait for the client (the socket time limit is far over the wait here), and no handler is left."""
    port_of, left, release = [], threading.Event(), threading.Event()

    def run():
        with serve_one("m.html", b"x" * (32 * 1024 * 1024)) as port:
            port_of.append(port)
            release.wait(30)
        left.set()

    t = threading.Thread(target=run)
    t.start()
    until(lambda: port_of, "the server is up")
    s = socket.create_connection(("127.0.0.1", port_of[0]), timeout=5)
    s.sendall(request("GET", "/m.html", OK, port_of[0]))
    until(lambda: any("process_request_thread" in t.name for t in threading.enumerate()), "the handler is writing")
    release.set()
    until(left.is_set, "the block ended", wait_s=5)
    t.join()
    assert alive_server_threads() == []
    s.close()
    assert capfd.readouterr().err == ""


def test_a_client_that_resets_the_connection_leaves_no_traceback(capfd):
    with serve_one("m.html", b"x" * (32 * 1024 * 1024)) as port:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close sends a reset
        s.sendall(request("GET", "/m.html", OK, port))
        until(lambda: any("process_request_thread" in t.name for t in threading.enumerate()))
        s.close()
    assert alive_server_threads() == []
    assert capfd.readouterr().err == ""


def test_the_threads_have_ended_when_the_block_fails_too():
    with pytest.raises(RuntimeError):
        with serve_one("m.html", b"x") as port:
            raw(port, request("GET", "/m.html", OK, port))
            raise RuntimeError("boom")
    assert alive_server_threads() == []


# render_png without a browser: what Chrome is told, and what is refused ----------------------------

def fake_chrome(tmp_path: Path, body: str) -> Path:
    f = tmp_path / "chrome"
    f.write_text("#!/bin/sh\n" + body)
    f.chmod(0o755)
    return f


def make_mockup(tmp_path: Path, text: str = "<p>x</p>") -> Path:
    repo = tmp_path / "repo"
    (repo / ".moshpit" / "design" / "v1").mkdir(parents=True, exist_ok=True)
    (repo / ".moshpit" / "design" / "v1" / "a.html").write_text(text)
    return repo


def test_chrome_maps_one_name_to_the_server_and_everything_else_to_nothing(tmp_path, monkeypatch):
    bind_rw(monkeypatch, tmp_path)  # the fake writes its argv outside the sandbox's private /tmp
    args = tmp_path / "args.txt"
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, f'printf "%s\\n" "$@" > {args}\n')))
    repo = make_mockup(tmp_path)
    with pytest.raises(render.RenderError):  # the fake draws no picture
        render.render_png(repo, FOLDER, "a.html", "a.png")
    lines = args.read_text().splitlines()
    rules = next(x for x in lines if x.startswith("--host-resolver-rules="))
    assert rules.startswith(f"--host-resolver-rules=MAP {MOCKUP_HOST} 127.0.0.1:")
    assert rules.endswith(", MAP * ~NOTFOUND") and "EXCLUDE" not in rules
    assert lines[-1] == f"http://{MOCKUP_HOST}/a.html"


@pytest.mark.parametrize("name", ["a b#.html", "../a.html", ".env", "a/b.html", "", "..", "a.html\n"])
def test_the_render_refuses_a_file_name_that_is_not_plain(tmp_path, monkeypatch, name):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    repo = make_mockup(tmp_path)
    with pytest.raises(render.RenderError, match="plain name"):
        render.render_png(repo, FOLDER, name, "a.png")


def test_the_render_refuses_a_folder_part_that_is_not_a_name(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    repo = make_mockup(tmp_path)
    for folder in ((".moshpit", "..", "design"), ("a/b",), ("",)):
        with pytest.raises(render.RenderError, match="plain name"):
            render.render_png(repo, folder, "a.html", "a.png")


def test_a_server_that_cannot_start_fails_the_render_without_a_host_path(tmp_path, monkeypatch):
    """The server starts in the render sandbox, in the driver: a bind cannot be made to fail there, so the driver is
    run in this process with a broken server, and the host is given the driver's answer."""
    from moshpit import sandbox
    from moshpit.flow import render_driver

    def broken(name, body):
        raise ServerError("the local render server could not start")

    monkeypatch.setattr(render_driver, "serve_one", broken)
    (tmp_path / render_driver.PAGE).write_bytes(b"<p>x</p>")
    monkeypatch.chdir(tmp_path)
    answer = render_driver.drive({"name": "a.html", "chrome": "/bin/true", "size": [400, 300], "timeout": 5,
                                  "grace": 1, "max_bytes": 1024})
    assert answer == {"error": "server"}
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda *a, **k: sandbox.RunResult(0, stdout=json.dumps(answer) + "\n"))
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    repo = make_mockup(tmp_path)
    with pytest.raises(render.RenderError) as err:
        render.render_png(repo, FOLDER, "a.html", "a.png")
    assert str(tmp_path) not in str(err.value) and "could not start" in str(err.value)


def test_the_render_stops_chrome_and_the_server_when_chrome_times_out(tmp_path, monkeypatch):
    marker = "31.53"  # a sleep no other test starts: its /proc cmdline finds it
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, f"sleep {marker}\n")))
    monkeypatch.setattr(render, "TIMEOUT_S", 1)
    repo = make_mockup(tmp_path)
    with pytest.raises(render.RenderError, match="timed out after 1s"):
        render.render_png(repo, FOLDER, "a.html", "a.png")
    assert sleepers(marker) == []
    assert alive_server_threads() == []  # and none was started on the host


def sleepers(marker: str) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        try:
            if p.name.isdigit() and (p / "cmdline").read_bytes() == f"sleep\0{marker}\0".encode():
                out.append(int(p.name))
        except OSError:
            continue
    return out


# The render sandbox: Chrome and the server share a private network namespace -----------------------------------

def python_chrome(tmp_path: Path, body: str) -> Path:
    """A fake Chrome in python (moshpit's own interpreter, which the render sandbox binds). `rules`: the value of
    --host-resolver-rules; `shot`: the --screenshot path; `out`: a file in tmp_path (bound writable by the test)."""
    f = tmp_path / "chrome"
    f.write_text(f"#!{sys.executable} -I\n"
                 "import json, socket, sys\n"
                 "args = dict(a.split('=', 1) for a in sys.argv[1:] if a.startswith('--') and '=' in a)\n"
                 "rules, shot = args.get('--host-resolver-rules', ''), args.get('--screenshot', '')\n"
                 f"out = {str(tmp_path / 'seen.json')!r}\n" + body)
    f.chmod(0o755)
    return f


def test_the_sandboxed_chrome_gets_the_page_from_mockup_invalid_with_the_csp(tmp_path, monkeypatch):
    """What the server in the render sandbox answers to the Chrome there: the mockup bytes at mockup.invalid with the
    CSP header, and a 404 (with the CSP too) for any other host name."""
    bind_rw(monkeypatch, tmp_path)
    monkeypatch.setenv("MOSHPIT_CHROME", str(python_chrome(tmp_path, (
        "port = int(rules.split('127.0.0.1:')[1].split(',')[0])\n"
        "def get(host):\n"
        "    s = socket.create_connection(('127.0.0.1', port), timeout=5)\n"
        "    s.sendall(f'GET /a.html HTTP/1.0\\r\\nHost: {host}\\r\\n\\r\\n'.encode())\n"
        "    data = b''\n"
        "    while chunk := s.recv(65536):\n"
        "        data += chunk\n"
        "    head, _, body = data.partition(b'\\r\\n\\r\\n')\n"
        "    lines = head.decode('latin-1').split('\\r\\n')\n"
        "    csp = [x.split(':', 1)[1].strip() for x in lines if x.lower().startswith('content-security-policy:')]\n"
        "    return {'status': int(lines[0].split()[1]), 'csp': csp, 'body': body.decode('latin-1')}\n"
        "json.dump({'ok': get('mockup.invalid'), 'other': get(f'127.0.0.1:{port}')}, open(out, 'w'))\n"
        "open(shot, 'wb').write(b'PNGDATA')\n"))))
    repo = make_mockup(tmp_path, "<p>THE-MOCKUP</p>")
    render.render_png(repo, FOLDER, "a.html", "a.png")
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["ok"] == {"status": 200, "csp": [MOCKUP_CSP], "body": "<p>THE-MOCKUP</p>"}
    assert seen["other"]["status"] == 404 and seen["other"]["csp"] == [MOCKUP_CSP]
    assert (repo.joinpath(*FOLDER) / "a.png").read_bytes() == b"PNGDATA"


def test_chrome_runs_in_a_network_namespace_of_its_own(tmp_path, monkeypatch):
    bind_rw(monkeypatch, tmp_path)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, f"readlink /proc/self/ns/net > {tmp_path}/netns\n")))
    repo = make_mockup(tmp_path)
    with pytest.raises(render.RenderError, match="no screenshot"):
        render.render_png(repo, FOLDER, "a.html", "a.png")
    assert (tmp_path / "netns").read_text().strip() not in ("", os.readlink("/proc/self/ns/net"))


def own_address() -> str | None:
    """The address of the host's default route (no packet is sent: a UDP connect only picks the source address)."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    return None


@pytest.mark.parametrize("which", ["loopback", "own address"])
def test_chrome_in_the_render_sandbox_cannot_connect_to_a_host_address(tmp_path, monkeypatch, which):
    """A listener on the host, at its loopback and at its own network address: an outbound connect from the render
    sandbox fails, and the listener is never reached."""
    address = "127.0.0.1" if which == "loopback" else own_address()
    if address is None:
        pytest.skip("the host has no network address")
    bind_rw(monkeypatch, tmp_path)
    with socket.create_server((address, 0)) as srv:
        srv.settimeout(0.5)
        port = srv.getsockname()[1]
        monkeypatch.setenv("MOSHPIT_CHROME", str(python_chrome(tmp_path, (
            "try:\n"
            f"    socket.create_connection(({address!r}, {port}), timeout=3).close()\n"
            "    seen = 'connected'\n"
            "except OSError as e:\n"
            "    seen = type(e).__name__\n"
            "json.dump(seen, open(out, 'w'))\n"))))
        repo = make_mockup(tmp_path)
        with pytest.raises(render.RenderError, match="no screenshot"):
            render.render_png(repo, FOLDER, "a.html", "a.png")
        with pytest.raises(OSError):  # timeout: nothing came in
            srv.accept()[0].close()
    assert json.loads((tmp_path / "seen.json").read_text()) != "connected"


# The real Chrome ----------------------------------------------------------------------------

def pixels(png: Path) -> set[tuple[int, int, int]]:
    """The distinct RGB colours of a PNG (8 bit, RGB or RGBA, as Chrome writes it)."""
    data = png.read_bytes()
    pos, idat, w, h, ct = 8, b"", 0, 0, 0
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w, h, depth, ct = struct.unpack(">IIBB", chunk[:10])
            assert depth == 8 and ct in (2, 6)
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + n
    bpp = 3 if ct == 2 else 4
    raw, stride, prev, colours = zlib.decompress(idat), w * bpp, bytearray(w * bpp), set()
    for y in range(h):
        f, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        colours.update(zip(line[0::bpp], line[1::bpp], line[2::bpp], strict=False))
        prev = line
    return colours


def png_of(tmp_path: Path, html: str, size=(400, 300)) -> Path:
    """Render `html` as a plain mockup of a fresh repo and return the picture."""
    repo = make_mockup(tmp_path, html)
    render.render_png(repo, FOLDER, "a.html", "out.png", size)
    return repo.joinpath(*FOLDER) / "out.png"


@NEEDS_CHROME
def test_the_picture_check_sees_magenta_on_a_plain_mockup(tmp_path):
    """The positive control for every table below: the detector finds the colour, the render path draws it."""
    assert CANARY in pixels(png_of(tmp_path, MAGENTA_PAGE))
    assert (0, 255, 0) in pixels(png_of(tmp_path, '<body style="margin:0;background:#00ff00">'))


@NEEDS_CHROME
def test_the_real_chrome_loads_the_page_from_mockup_invalid_under_the_csp(tmp_path):
    """The page turns magenta only when its own script sees it at http://mockup.invalid with an opaque origin (the
    CSP's `sandbox` without allow-same-origin), so the header reached the Chrome in the render sandbox. Served from
    anywhere Chrome cannot reach, there is no magenta."""
    page = ('<body style="margin:0;background:#00ff00"><script>'
            'if (location.href === "http://mockup.invalid/a.html" && window.origin === "null")'
            ' document.body.style.background = "#ff00ff";</script>')
    assert CANARY in pixels(png_of(tmp_path, page))


class Victim:
    """A second loopback server on its own port. Every path is a solid magenta page, and it counts requests."""

    def __init__(self, address: str, family=socket.AF_INET):
        outer = self
        self.hits = 0

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                body = MAGENTA_PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *a):
                pass

        class S(http.server.ThreadingHTTPServer):
            address_family = family
            daemon_threads = False

            def handle_error(self, *a):
                pass

        self.srv = S((address, 0), H)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.t.join(timeout=5)


@pytest.fixture
def victims():
    made = {}
    made["v4"] = Victim("127.0.0.1")
    made["v4b"] = Victim("127.0.0.2")  # the whole 127/8 is loopback on Linux
    try:
        made["v6"] = Victim("::1", socket.AF_INET6)
    except OSError:
        pass  # no IPv6 here: that row is skipped below
    yield made
    for v in made.values():
        v.close()


def target_url(victims, host: str) -> str | None:
    v = {"127.0.0.1": "v4", "localhost": "v4", "127.0.0.2": "v4b", "[::1]": "v6"}[host]
    return f"http://{host}:{victims[v].port}/victim" if v in victims else None


def vector_page(vector: str, url: str) -> str:
    base = '<body style="margin:0;background:#fff">'
    return {
        "location.href": f'{base}<script>location.href = "{url}";</script>',
        "meta refresh": f'<meta http-equiv="refresh" content="0;url={url}">{base}',
        "a.click": f'{base}<a id="a" href="{url}">go</a><script>document.getElementById("a").click();</script>',
        "window.open": f'{base}<script>window.open("{url}", "_self");</script>',
        "form": f'{base}<form id="f" action="{url}" method="post"></form><script>f.submit();</script>',
        "iframe": f'{base}<iframe src="{url}" style="width:400px;height:300px;border:0"></iframe>',
        "img": f'{base}<img src="{url}" style="width:400px;height:300px">',
        "fetch": f'{base}<script>fetch("{url}", {{mode: "no-cors"}}).then(() => {{ document.body.style.background = "#ff00ff"; }})'
                 f'.catch(() => {{}});</script>',
    }[vector]


VECTORS = ["location.href", "meta refresh", "a.click", "window.open", "form", "iframe", "img", "fetch"]
HOSTS = ["127.0.0.1", "localhost", "[::1]", "127.0.0.2"]


@NEEDS_CHROME
@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("vector", VECTORS)
def test_a_mockup_cannot_show_another_local_server_whatever_the_vector(tmp_path, victims, host, vector):
    """Loopback is open for the render's own server only: a navigation, a frame, an image or a fetch to any other
    port, name or address renders nothing of the other server. The magenta page is that server's answer."""
    url = target_url(victims, host)
    if url is None:
        pytest.skip("no IPv6 loopback")
    png = png_of(tmp_path, vector_page(vector, url))
    assert CANARY not in pixels(png)


@NEEDS_CHROME
def test_the_victim_is_never_asked(tmp_path, victims):
    """Not only the picture: the other server gets no request at all (no read, no side effect)."""
    for host in ("127.0.0.1", "127.0.0.2"):
        for vector in ("location.href", "form"):
            png_of(tmp_path, vector_page(vector, target_url(victims, host)))
    assert sum(v.hits for v in victims.values()) == 0


# One root: the bytes come from a path moshpit names, with no link below the repo ----------------

@pytest.fixture
def layout(tmp_path):
    """A git repo with a design folder, and an `outside` folder that holds a magenta page and the same tree."""
    repo = tmp_path / "repo"
    init_repo(repo)
    outside = tmp_path / "outside"
    (outside / "design" / "v1").mkdir(parents=True)
    (outside / "v1").mkdir()
    (outside / "moshpit" / "design" / "v1").mkdir(parents=True)
    for d in (outside, outside / "design" / "v1", outside / "v1", outside / "moshpit" / "design" / "v1"):
        (d / "a.html").write_text(MAGENTA_PAGE)
    (outside / "canary.html").write_text(MAGENTA_PAGE)
    return repo, outside


def link_layout(repo: Path, outside: Path, kind: str) -> None:
    """Build `repo/.moshpit/design/v1/a.html` so that the mockup is a link (or sits behind one) to the magenta page."""
    moshpit, design_dir = repo / ".moshpit", repo / ".moshpit" / "design"
    if kind == "mockup link":
        (design_dir / "v1").mkdir(parents=True)
        (design_dir / "v1" / "a.html").symlink_to(outside / "canary.html")
    elif kind == "version link":
        design_dir.mkdir(parents=True)
        (design_dir / "v1").symlink_to(outside / "v1")
    elif kind == "design link":
        moshpit.mkdir()
        design_dir.symlink_to(outside / "design")
    elif kind == "moshpit link":
        moshpit.symlink_to(outside / "moshpit")
    elif kind == "plain":
        (design_dir / "v1").mkdir(parents=True)
        (design_dir / "v1" / "a.html").write_text(MAGENTA_PAGE)
    else:
        raise AssertionError(kind)


LINKS = ["mockup link", "version link", "design link", "moshpit link"]


def no_canary_and_no_path(png: Path, message: str, tmp_path: Path) -> None:
    if png.exists():
        assert CANARY not in pixels(png)
    assert str(tmp_path) not in message and "/home/" not in message


@NEEDS_CHROME
@pytest.mark.parametrize("kind", LINKS)
def test_render_never_reads_the_mockup_through_a_link(layout, tmp_path, kind):
    repo, outside = layout
    link_layout(repo, outside, kind)
    png, message = repo / ".moshpit" / "design" / "v1" / "out.png", ""
    try:
        render.render_png(repo, FOLDER, "a.html", "out.png", (400, 300))
    except render.RenderError as e:
        message = str(e)
    assert not png.exists() or CANARY not in pixels(png)
    assert message, "a link must be refused, not drawn"
    no_canary_and_no_path(png, message, tmp_path)


@NEEDS_CHROME
@pytest.mark.parametrize("file", ["../../../../outside/canary.html", "../v1/a.html", "/etc/hostname", "a/../a.html", ".env"])
def test_render_refuses_a_file_name_that_climbs_out(layout, tmp_path, file):
    repo, outside = layout
    link_layout(repo, outside, "plain")
    png = repo / ".moshpit" / "design" / "v1" / "out.png"
    with pytest.raises(render.RenderError) as err:
        render.render_png(repo, FOLDER, file, "out.png", (400, 300))
    assert not png.exists()
    no_canary_and_no_path(png, str(err.value), tmp_path)


@pytest.fixture
def conn_of(tmp_path):
    db.init_db(tmp_path / "x.db")
    c = db.connect(tmp_path / "x.db")
    c.execute("PRAGMA foreign_keys = OFF")  # no project row: these tests are about files
    yield c
    c.close()


def screens_yaml(repo: Path, file: str, png: str = "a.png", phone: str = "a.phone.png") -> None:
    (repo / ".moshpit" / "design" / "v1" / "screens.yaml").write_text(
        f"screens:\n- id: a\n  title: a\n  file: '{file}'\n  png: '{png}'\n  phone_png: '{phone}'\n")


def rerender_message(conn, repo: Path) -> str:
    """The text of what rerender says. A link below the repo may also make git refuse to commit: that is a refusal
    too, and it carries no picture."""
    try:
        out = design.rerender(conn, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")
    except Exception as e:  # noqa: BLE001  (git refusing a path behind a link)
        return str(e)
    return " ".join(out["errors"])


@NEEDS_CHROME
@pytest.mark.parametrize("kind", LINKS)
def test_rerender_never_reads_the_mockup_through_a_link(layout, tmp_path, conn_of, kind):
    repo, outside = layout
    link_layout(repo, outside, kind)
    (repo / ".moshpit" / "design" / "v1" / "screens.yaml").write_text(  # through the link when there is one
        "screens:\n- {id: a, title: a, file: a.html, png: a.png, phone_png: a.phone.png}\n")
    message = rerender_message(conn_of, repo)
    for png in (repo / ".moshpit" / "design" / "v1" / "a.png", repo / ".moshpit" / "design" / "v1" / "a.phone.png",
                outside / "v1" / "a.png", outside / "design" / "v1" / "a.png", outside / "moshpit" / "design" / "v1" / "a.png"):
        if png.exists():
            assert CANARY not in pixels(png)
    no_canary_and_no_path(tmp_path / "none.png", message, tmp_path)


@NEEDS_CHROME
@pytest.mark.parametrize(("file", "png", "phone"), [
    ("../../../../outside/canary.html", "a.png", "a.phone.png"), ("/etc/hostname", "a.png", "a.phone.png"),
    ("../v1/a.html", "a.png", "a.phone.png"), ("a.html", "../../../../outside/x.png", "a.phone.png"),
    ("a.html", "a.png", "../../../../outside/y.png"), ("a.html", "/tmp/moshpit-x.png", "a.phone.png"),
    ("", "a.png", "a.phone.png"), (".env", "a.png", "a.phone.png"), ("a.html", "a.png", "/tmp/moshpit-y.png"),
    ("b.html", "a.png", "a.phone.png"), ("a.html", "b.png", "a.phone.png"), ("a.html", "a.png", "b.phone.png"),
    ("a.html", "a.png", "a.png"), ("a.htm", "a.png", "a.phone.png"),
])
def test_rerender_refuses_a_screens_yaml_name_that_is_not_plain(layout, tmp_path, conn_of, file, png, phone):
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, file, png, phone)
    out = design.rerender(conn_of, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")
    assert out["rendered"] == 0 and len(out["errors"]) == 1
    assert "plain file names" in out["errors"][0] and str(tmp_path) not in out["errors"][0]
    assert not (outside / "x.png").exists() and not (outside / "y.png").exists()
    assert not (repo / ".moshpit" / "design" / "v1" / "a.png").exists()


@NEEDS_CHROME
@pytest.mark.parametrize("which", ["a.png", "a.phone.png"])
def test_rerender_does_not_write_a_picture_through_a_link(layout, conn_of, which):
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, "a.html")
    target = outside / "target.png"
    target.write_bytes(b"KEEP")
    (repo / ".moshpit" / "design" / "v1" / which).symlink_to(target)
    out = design.rerender(conn_of, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")
    assert out["rendered"] == 1 and target.read_bytes() == b"KEEP"
    assert not (repo / ".moshpit" / "design" / "v1" / which).is_symlink()


@NEEDS_CHROME
def test_a_plain_screen_renders_through_rerender(layout, conn_of):
    """The positive control for the root table: the same layout without a link draws the magenta mockup."""
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, "a.html")
    out = design.rerender(conn_of, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")
    assert out["rendered"] == 1 and out["errors"] == []
    assert CANARY in pixels(repo / ".moshpit" / "design" / "v1" / "a.png")


def cap_page(char: str) -> bytes:
    """A page of exactly MAX_HTML characters, mostly one many-byte character."""
    head, tail = "<p>", "</p>"
    return (head + char * (design.MAX_HTML - len(head) - len(tail)) + tail).encode()


UNREADABLE_PAGES = {
    "latin-1 byte": b"<p>caf\xe9</p>",
    "lone continuation byte": b"<p>\x80</p>",
    "utf-16 with a byte order mark": "<p>hi</p>".encode("utf-16"),
}
PAGES_AT_THE_CAP = {
    "3-byte characters": cap_page("\u20ac"),
    "4-byte characters": cap_page("\U0001f600"),
}


@pytest.mark.parametrize("name", list(UNREADABLE_PAGES))
def test_rerender_answers_422_for_a_stored_mockup_that_is_not_utf8(layout, conn_of, name):
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, "a.html")
    (repo / ".moshpit" / "design" / "v1" / "a.html").write_bytes(UNREADABLE_PAGES[name])
    with pytest.raises(GateError) as err:
        design.rerender(conn_of, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")
    assert err.value.status == 422 and err.value.code == "MOCKUP_UNREADABLE"


@pytest.mark.parametrize("name", list(PAGES_AT_THE_CAP))
def test_rerender_accepts_a_stored_mockup_of_max_html_many_byte_characters(layout, conn_of, monkeypatch, name):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")  # the gate is under test, not the picture
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, "a.html")
    page = PAGES_AT_THE_CAP[name]
    (repo / ".moshpit" / "design" / "v1" / "a.html").write_bytes(page)
    assert len(page.decode()) == design.MAX_HTML and len(page) > design.MAX_HTML  # more bytes than characters
    design.rerender(conn_of, None, {"id": "p1", "repo_path": str(repo)}, 1, actor_id="t")  # no GateError


@pytest.mark.parametrize("prefix", ["/home/someone", "/Users/someone"])
def test_write_mockup_scrubs_the_home_prefix_from_the_saved_page(layout, conn_of, monkeypatch, prefix):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    monkeypatch.setattr("moshpit.privacy.os_user", lambda: "someone")
    monkeypatch.setenv("HOME", "/home/someone")
    repo, _ = layout
    project = {"id": "p1", "repo_path": str(repo)}
    design.write_mockup(conn_of, None, project, "a", f'<p>{prefix}/notes/x.txt</p><img src="{prefix}/logo.png">',
                        actor_type="agent", actor_id="t")
    saved = (repo / ".moshpit" / "design" / "v1" / "a.html").read_text()
    assert prefix not in saved and saved == "<p>~/notes/x.txt</p><img src=\"~/logo.png\">"


@pytest.mark.parametrize("kind", [*LINKS, "plain"])
def test_write_mockup_never_writes_through_a_link(layout, tmp_path, conn_of, monkeypatch, kind):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    repo, outside = layout
    link_layout(repo, outside, kind)
    if kind == "mockup link":
        (outside / "canary.html").write_text("OUTSIDE")
    before = {p: p.read_bytes() for p in outside.rglob("*.html")}
    project = {"id": "p1", "repo_path": str(repo)}
    if kind in ("plain", "mockup link"):  # a link at the file name is replaced as a name, never written through
        out = design.write_mockup(conn_of, None, project, "a", "<p>new</p>", actor_type="agent", actor_id="t")
        assert out["screen"] == "a"
        page = repo / ".moshpit" / "design" / "v1" / "a.html"
        assert page.read_text() == "<p>new</p>" and not page.is_symlink()
        assert {p: p.read_bytes() for p in outside.rglob("*.html")} == before
        return
    with pytest.raises(GateError) as err:
        design.write_mockup(conn_of, None, project, "a", "<p>new</p>", actor_type="agent", actor_id="t")
    assert err.value.status == 422 and str(tmp_path) not in str(err.value)
    assert {p: p.read_bytes() for p in outside.rglob("*.html")} == before  # nothing outside was written


# One writer: every write under the design folder, raced by a link or a folder swap ---------------------------

PNG_CHROME = ('for a in "$@"; do case "$a" in --screenshot=*) printf PNGDATA > "${a#--screenshot=}";; esac; done\n')


class Racer:
    """A thread that keeps trying to make a write land outside: `link` puts a symlink to a victim file at each name
    (renamed over it, so there is no gap), `swap` keeps turning the folder into a link to a folder of victims."""

    def __init__(self, folder: Path, names: list[str], victims: Path, mode: str):
        self.folder, self.names, self.victims, self.mode = folder, names, victims, mode
        self.stop, self.rounds = threading.Event(), 0
        self.t = threading.Thread(target=self.run)

    def run(self) -> None:
        n = 0
        while not self.stop.is_set():
            n += 1
            with contextlib.suppress(OSError):
                if self.mode == "link":
                    for name in self.names:
                        tmp = self.folder / f".racer{n}"
                        os.symlink(self.victims / name, tmp)
                        os.replace(tmp, self.folder / name)
                else:
                    real = self.folder.with_name(self.folder.name + ".real")
                    os.rename(self.folder, real)
                    os.symlink(self.victims, self.folder)
                    os.unlink(self.folder)
                    os.rename(real, self.folder)
            self.rounds = n

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
        self.t.join()


@pytest.fixture
def raced(layout, conn_of, monkeypatch, tmp_path):
    """A repo whose design folder holds a plain screen `a`, victim files outside it, and a fake Chrome that draws."""
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, PNG_CHROME)))
    repo, outside = layout
    link_layout(repo, outside, "plain")
    screens_yaml(repo, "a.html")
    victims = tmp_path / "victims"
    victims.mkdir()
    for name in ("a.html", "a.png", "a.phone.png", "screens.yaml", "accepted"):
        (victims / name).write_bytes(b"KEEP")
    conn_of.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES ('p1', 1, 1, 'x')")
    conn_of.commit()
    return repo, victims, {"id": "p1", "repo_path": str(repo)}


def victims_kept(victims: Path) -> bool:
    return all(p.read_bytes() == b"KEEP" for p in victims.iterdir())


WRITERS = ["render_png", "write_mockup", "write_accepted", "rerender"]
RACES = ["link", "swap"]


@pytest.mark.parametrize("race", RACES)
@pytest.mark.parametrize("writer", WRITERS)
def test_no_writer_under_the_design_folder_follows_a_link_that_is_raced_in(raced, conn_of, writer, race):
    """Each writer runs while a racer keeps a link at its names, or keeps swapping the folder for a link. The
    victims outside the repo must keep their bytes. A write may fail (the folder was a link at that moment): the
    victims are the assertion."""
    repo, victims, project = raced
    design_root = repo / ".moshpit" / "design"
    folder = design_root / "v1" if writer != "write_accepted" else design_root
    names = {"render_png": ["a.png", "a.phone.png"], "write_mockup": ["a.html", "a.png", "a.phone.png", "screens.yaml"],
             "rerender": ["a.png", "a.phone.png"], "write_accepted": ["accepted"]}[writer]
    calls = {
        "render_png": lambda: render.render_png(repo, FOLDER, "a.html", "a.png", (400, 300)),
        "write_mockup": lambda: design.write_mockup(conn_of, None, project, "a", "<p>x</p>", actor_type="agent", actor_id="t"),
        "rerender": lambda: design.rerender(conn_of, None, project, 1, actor_id="t"),
        "write_accepted": lambda: design.write_accepted(conn_of, project),
    }
    with Racer(folder, names, victims, race) as racer:
        for _ in range(8):
            with contextlib.suppress(Exception):
                calls[writer]()
            # the racer must have run alongside: wait for it to have gone round at least once per call
            until(lambda n=racer.rounds: racer.rounds > n, "the racer ran", wait_s=10)
    assert victims_kept(victims)


@pytest.mark.parametrize("accepted", [None, b"0\n"])
def test_a_failed_accept_never_puts_its_file_back_through_a_folder_swapped_for_a_link(raced, conn_of, monkeypatch,
                                                                                    accepted):
    """The accepted file is written, then the commit fails, and in between the design folder became a link to a
    folder of victims. Putting the old bytes back (or removing a new file) must not reach through that link."""
    repo, victims, project = raced
    design_root = repo / ".moshpit" / "design"
    if accepted is not None:
        (design_root / "accepted").write_bytes(accepted)

    def swap_then_fail(*_a, **_k):
        os.rename(design_root, design_root.with_name("design.real"))
        os.symlink(victims, design_root)
        raise RuntimeError("git add failed")

    monkeypatch.setattr(design, "commit_paths", swap_then_fail)
    with pytest.raises(Exception):  # noqa: B017  (the write fails: which error is not the point)
        design.write_accepted(conn_of, project)
    assert (victims / "accepted").read_bytes() == b"KEEP"
    assert victims_kept(victims)
    assert (repo / ".moshpit" / "design.real" / "accepted").read_bytes() == b"1\n"  # the new bytes stay, uncommitted


@pytest.mark.parametrize("name", ["a.png", "a.phone.png"])
def test_a_picture_is_never_made_at_the_path_chrome_was_given(tmp_path, monkeypatch, name):
    """Chrome draws into a private folder: the path it gets is not under the design folder."""
    bind_rw(monkeypatch, tmp_path)  # the fake writes its argv outside the sandbox's private /tmp
    args = tmp_path / "args.txt"
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, f'printf "%s\\n" "$@" > {args}\n' + PNG_CHROME)))
    repo = make_mockup(tmp_path)
    render.render_png(repo, FOLDER, "a.html", name)
    shot = next(x for x in args.read_text().splitlines() if x.startswith("--screenshot="))
    assert str(repo) not in shot and "moshpit-chrome-" in shot
    assert (repo.joinpath(*FOLDER) / name).read_bytes() == b"PNGDATA"


# screens.yaml written by an agent: an entry of any shape ------------------------------------------------------

def yaml_with(repo: Path, body: str) -> None:
    (repo / ".moshpit" / "design" / "v1" / "screens.yaml").write_text(body)


GOOD = "- {id: a, title: a, file: a.html, png: a.png, phone_png: a.phone.png}\n"
BAD_ENTRIES = {
    "no id": "- {title: x, file: x.html, png: x.png, phone_png: x.phone.png}\n",
    "a string": "- just a string\n", "a number": "- 7\n", "null": "- null\n", "a list": "- [a, b]\n",
    "id is a number": "- {id: 5, file: 5.html, png: 5.png, phone_png: 5.phone.png}\n",
    "id is a list": "- {id: [a], file: a.html}\n",
    "huge id": "- {id: '" + "x" * 20_000 + "', file: x.html, png: x.png, phone_png: x.phone.png}\n",
    "id with a newline": "- {id: \"a\\n\", file: \"a\\n.html\", png: \"a\\n.png\", phone_png: \"a\\n.phone.png\"}\n",
    "id with a slash": "- {id: a/b, file: a/b.html, png: a/b.png, phone_png: a/b.phone.png}\n",
    "missing png": "- {id: b, file: b.html}\n",
}


@pytest.mark.parametrize("bad", list(BAD_ENTRIES))
def test_rerender_answers_for_an_entry_of_any_shape_and_still_renders_the_good_one(raced, conn_of, bad):
    repo, _, project = raced
    yaml_with(repo, "screens:\n" + BAD_ENTRIES[bad] + GOOD)
    out = design.rerender(conn_of, None, project, 1, actor_id="t")
    assert out["rendered"] == 1 and len(out["errors"]) == 1  # the good screen is done, the bad one is named
    assert out["errors"][0].startswith("screen 1: ") and len(out["errors"][0]) < 200  # never the agent's id
    assert (repo / ".moshpit" / "design" / "v1" / "a.png").read_bytes() == b"PNGDATA"


@pytest.mark.parametrize("body", ["- a\n- b\n", "screens: 5\n", "screens: {a: 1}\n", "5\n", "screens:\n"])
def test_rerender_of_a_screens_yaml_without_a_list_of_screens_is_a_404(raced, conn_of, body):
    repo, _, project = raced
    yaml_with(repo, body)
    with pytest.raises(GateError) as err:
        design.rerender(conn_of, None, project, 1, actor_id="t")
    assert err.value.status == 404


@pytest.mark.parametrize("bad", ["no id", "a string", "id with a newline", "huge id"])
def test_a_screen_written_after_a_bad_entry_drops_the_entry_and_the_other_readers_cope(raced, conn_of, bad):
    repo, _, project = raced
    yaml_with(repo, "screens:\n" + BAD_ENTRIES[bad] + GOOD)
    assert [s["id"] for s in design.read_screens(repo, 1)] == ["a"]
    design.write_mockup(conn_of, None, project, "b", "<p>b</p>", actor_type="agent", actor_id="t")
    assert [s["id"] for s in design.read_screens(repo, 1)] == ["a", "b"]


# a hand-edited screens.yaml repeats an id: only the first entry of it is kept ------------------------------------------------------------

def entry_of(sid: str, title: str) -> str:
    return (f"- {{id: {sid}, title: {title}, file: {sid}.html, png: {sid}.png, phone_png: {sid}.phone.png}}\n")


def test_two_entries_of_one_id_give_one_screen_and_its_pin_once(raced, conn_of):
    repo, _, project = raced
    yaml_with(repo, "screens:\n" + entry_of("a", "first") + entry_of("a", "second"))
    screens = design.read_screens(repo, 1)
    assert [s["id"] for s in screens] == ["a"] and screens[0]["title"] == "first"  # the first entry wins
    design.add_comment(conn_of, None, project, screen="a", x=50.0, y=50.0, text="pin", author="h", version=1)
    shown = design.get_design(conn_of, project)["versions"][0]
    assert [s["id"] for s in shown["screens"]] == ["a"]  # one screen, so its pin shows once and not merged twice


def test_three_entries_two_ids_keep_the_first_of_each_in_file_order(raced):
    repo, _, _ = raced
    yaml_with(repo, "screens:\n" + entry_of("b", "b1") + entry_of("a", "a1") + entry_of("b", "b2"))
    screens = design.read_screens(repo, 1)
    assert [s["id"] for s in screens] == ["b", "a"]
    assert [s["title"] for s in screens] == ["b1", "a1"]


def test_write_mockup_after_a_repeated_id_writes_unique_ids(raced, conn_of):
    repo, _, project = raced
    yaml_with(repo, "screens:\n" + entry_of("a", "first") + entry_of("a", "second") + entry_of("b", "b1"))
    design.write_mockup(conn_of, None, project, "c", "<p>c</p>", actor_type="agent", actor_id="t")
    written = yaml.safe_load((repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_text())
    ids = [s["id"] for s in written["screens"]]
    assert ids == ["a", "b", "c"]  # no id twice: the writer replaces by id and the reader kept the first of each


def test_a_repeated_id_is_drawn_counted_and_saved_once_in_the_new_version(raced, conn_of, monkeypatch, tmp_path):
    repo, _, project = raced
    yaml_with(repo, "screens:\n" + entry_of("a", "first") + entry_of("a", "second"))
    bind_rw(monkeypatch, tmp_path)  # the fake logs its --screenshot targets outside the sandbox's private /tmp
    log = tmp_path / "shots.txt"
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path,
        f'for a in "$@"; do case "$a" in --screenshot=*) printf PNGDATA > "${{a#--screenshot=}}"; '
        f'echo "${{a#--screenshot=}}" >> {log};; esac; done\n')))
    out = design.rerender(conn_of, None, project, 1, actor_id="t")
    assert out["rendered"] == 1 and out["errors"] == []  # counted once, nothing to report
    assert len(log.read_text().splitlines()) == 2  # drawn once: the desktop and phone shot of the one screen
    new = design.next_version(conn_of, None, project, actor_id="t")
    written = yaml.safe_load((repo / ".moshpit" / "design" / f"v{new}" / "screens.yaml").read_text())
    assert [s["id"] for s in written["screens"]] == ["a"]  # saved once in the new version
    assert written["screens"][0]["title"] == "first"  # the first entry wins, as read_screens_strict keeps it


def test_next_version_does_not_invent_a_screens_yaml(raced, conn_of):
    """The copy keeps one entry per id and nothing else: a version with no screens.yaml stays without one."""
    repo, _, project = raced
    (repo / ".moshpit" / "design" / "v1" / "screens.yaml").unlink()
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    assert not (repo / ".moshpit" / "design" / "v2" / "screens.yaml").exists()


def test_next_version_carries_an_unparseable_screens_yaml_over_as_it_is(raced, conn_of):
    """A yaml the dedup cannot read is copied as the agent wrote it: the rewrite must not turn the copy into a 422."""
    repo, _, project = raced
    yaml_with(repo, "screens: [")  # does not parse
    body = (repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_bytes()
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    assert (repo / ".moshpit" / "design" / "v2" / "screens.yaml").read_bytes() == body


def test_the_copy_keeps_a_screens_yaml_without_repeats_byte_identical(raced, conn_of):
    """No repeated id: the copy keeps the file as the agent wrote it — comment, extra key and bad entry included."""
    repo, _, project = raced
    yaml_with(repo, "# the agent's comment\n"
            "screens:\n"
            "- {id: a, title: a, file: a.html, png: a.png, phone_png: a.phone.png, when: 2020-01-02}\n"
            "- {id: b, title: b, file: b.html, png: b.png, phone_png: b.phone.png}\n"
            "- {id: c, file: c.html}\n"  # malformed: no png and no phone_png, kept as it is
            "- just a string\n")  # malformed: no id at all, kept as it is
    before = (repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_bytes()
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    assert (repo / ".moshpit" / "design" / "v2" / "screens.yaml").read_bytes() == before


@pytest.mark.parametrize("body", ["- {id: a, title: a, file: a.html, png: a.png, phone_png: a.phone.png}\n"
                                  "- {id: b, title: b, file: b.html, png: b.png, phone_png: b.phone.png}\n",
                                  "screns:\n- {id: a, file: a.html}\n", ""])
def test_the_copy_keeps_a_screens_yaml_of_another_shape_byte_identical(raced, conn_of, body):
    """A file that is not {screens: [list]} — a top-level list, a misspelt key, an empty file: the copy keeps it."""
    repo, _, project = raced
    yaml_with(repo, body)
    before = (repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_bytes()
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    assert (repo / ".moshpit" / "design" / "v2" / "screens.yaml").read_bytes() == before


def test_the_copy_drops_only_the_later_entry_of_a_repeated_id(raced, conn_of):
    """A repeat is gone from the copy; every other entry and key stays as the agent wrote it."""
    repo, _, project = raced
    yaml_with(repo, "screens:\n"
            "- {id: a, title: first, file: a.html, png: a.png, phone_png: a.phone.png, when: 2020-01-02}\n"
            "- {id: a, title: second, file: a.html, png: a.png, phone_png: a.phone.png}\n"
            "- {id: b, file: b.html}\n")  # malformed: kept as it is
    new = design.next_version(conn_of, None, project, actor_id="t")
    written = yaml.safe_load((repo / ".moshpit" / "design" / f"v{new}" / "screens.yaml").read_text())
    assert [s["id"] for s in written["screens"]] == ["a", "b"]  # the later a is gone, the bad entry stays
    assert written["screens"][0]["title"] == "first"  # the first entry wins
    assert "when" in written["screens"][0]  # the extra key survives the write
    assert written["screens"][1] == {"id": "b", "file": "b.html"}


@pytest.mark.parametrize("bad", ["when: 2020-13-45", "n: !!int abc"])
def test_the_copy_keeps_a_screens_yaml_that_does_not_load_verbatim(raced, conn_of, bad):
    """A value the parser rejects (a bad date, a bad tag): the copy keeps the bytes, as main does."""
    repo, _, project = raced
    yaml_with(repo, f"screens:\n- id: a\n  title: a\n  file: a.html\n  png: a.png\n"
            f"  phone_png: a.phone.png\n  {bad}\n")
    before = (repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_bytes()
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    assert (repo / ".moshpit" / "design" / "v2" / "screens.yaml").read_bytes() == before


@pytest.mark.parametrize("shape", ["screens.yaml link", "screens.yaml fifo"])
def test_write_mockup_answers_422_when_screens_yaml_is_not_a_plain_file(raced, conn_of, tmp_path, shape):
    repo, victims, project = raced
    target = repo / ".moshpit" / "design" / "v1" / "screens.yaml"
    target.unlink()
    if shape.endswith("link"):
        target.symlink_to(victims / "screens.yaml")
    else:
        os.mkfifo(target)
    before = (repo / ".moshpit" / "design" / "v1" / "a.html").read_bytes()
    with pytest.raises(GateError) as err:
        design.write_mockup(conn_of, None, project, "b", "<p>b</p>", actor_type="agent", actor_id="t")
    assert err.value.status == 422 and err.value.code == "UNSAFE_DESIGN_PATH" and str(tmp_path) not in str(err.value)
    assert (repo / ".moshpit" / "design" / "v1" / "a.html").read_bytes() == before
    assert not (repo / ".moshpit" / "design" / "v1" / "b.html").exists()  # nothing was written before the refusal
    assert victims_kept(victims)


@pytest.mark.parametrize("screen", ["a\n", "a b", "../a", "A", "", "x" * 41, "a.png"])
def test_write_mockup_refuses_a_screen_id_that_is_not_a_screen_id(raced, conn_of, screen):
    repo, _, project = raced
    with pytest.raises(GateError) as err:
        design.write_mockup(conn_of, None, project, screen, "<p>x</p>", actor_type="agent", actor_id="t")
    assert err.value.code == "BAD_SCREEN"


def test_a_failed_render_leaves_no_old_picture_and_a_linked_one_is_removed_not_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake_chrome(tmp_path, "exit 0\n")))  # draws nothing
    repo = make_mockup(tmp_path)
    folder = repo.joinpath(*FOLDER)
    victim = tmp_path / "victim.png"
    victim.write_bytes(b"KEEP")
    (folder / "a.png").write_bytes(b"OLD")
    (folder / "b.png").symlink_to(victim)
    for name in ("a.png", "b.png"):
        with pytest.raises(render.RenderError, match="no screenshot"):
            render.render_png(repo, FOLDER, "a.html", name)
        assert not (folder / name).exists() and not (folder / name).is_symlink()
    assert victim.read_bytes() == b"KEEP"


# next_version: a link in the design folder is never copied into the new version -------------------------------

def committed_text(repo: Path) -> str:
    """Every byte HEAD holds under .moshpit/design, as text."""
    out = subprocess.run(["git", "-C", str(repo), "grep", "-h", "-a", "", "HEAD", "--", ".moshpit/design"],
                         capture_output=True, text=True, errors="replace")
    return out.stdout


def plant(folder: Path, kind: str, victims: Path) -> None:
    secret = victims / "secret.txt"
    secret.write_bytes(b"VICTIMSECRET")
    if kind == "file link":
        (folder / "z.png").symlink_to(secret)
    elif kind == "dangling link":
        (folder / "z.png").symlink_to(victims / "nothing")
    elif kind == "folder link":
        (folder / "z").symlink_to(victims)
    elif kind == "fifo":
        os.mkfifo(folder / "z.png")
    elif kind == "plain subfolder":
        (folder / "z").mkdir()
        (folder / "z" / "x.png").write_bytes(b"SUBFOLDERBYTES")
    elif kind == "link in a subfolder":
        (folder / "z").mkdir()
        (folder / "z" / "x.png").symlink_to(secret)


@pytest.mark.parametrize("kind", ["file link", "dangling link", "folder link", "fifo", "plain subfolder",
                                  "link in a subfolder"])
def test_next_version_copies_plain_files_only(raced, conn_of, tmp_path, kind):
    """The design folder holds only plain files today. A link, a FIFO or a folder an agent put there is left out of
    the copy: the bytes behind a link are in neither the new folder nor the commit."""
    repo, victims, project = raced
    folder = repo / ".moshpit" / "design" / "v1"
    (folder / "a.png").write_bytes(b"PNGDATA")
    plant(folder, kind, victims)
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    new = repo / ".moshpit" / "design" / "v2"
    assert (new / "a.html").read_bytes() == (folder / "a.html").read_bytes()  # the plain files are copied
    assert (new / "a.png").read_bytes() == b"PNGDATA" and (new / "screens.yaml").is_file()
    assert sorted(p.name for p in new.iterdir()) == ["a.html", "a.png", "screens.yaml"]
    assert "VICTIMSECRET" not in committed_text(repo) and "SUBFOLDERBYTES" not in committed_text(repo)
    assert victims_kept_but_secret(victims)


def victims_kept_but_secret(victims: Path) -> bool:
    return all(p.read_bytes() in (b"KEEP", b"VICTIMSECRET") for p in victims.iterdir())


@pytest.mark.parametrize("kind", ["version link", "design link"])
def test_next_version_refuses_when_the_folder_is_a_link(raced, conn_of, tmp_path, kind):
    repo, victims, project = raced
    design_root = repo / ".moshpit" / "design"
    plant(design_root / "v1", "file link", victims)
    real = design_root / "v1"
    moved = tmp_path / "moved"
    if kind == "version link":
        real.rename(moved)
        real.symlink_to(moved)
    else:
        design_root.rename(moved)
        design_root.symlink_to(moved)
    with pytest.raises(GateError) as err:
        design.next_version(conn_of, None, project, actor_id="t")
    assert err.value.status == 422 and err.value.code == "UNSAFE_DESIGN_PATH" and str(tmp_path) not in str(err.value)
    assert "VICTIMSECRET" not in committed_text(repo)


# screens.yaml that does not parse: every reader copes --------------------------------------------------------

UNPARSABLE = {
    "open bracket": b"screens: [",
    "tab indent": b"screens:\n\t- id: a\n",
    "unknown tag": b"screens: !!python/object:os.system x\n",
    "binary": bytes(range(128, 256)) * 4,
    "deep nesting": b"screens: " + b"[" * 20_000,
    "alias bomb": (b"a: &a [x, x, x, x, x, x, x, x, x]\n" + b"".join(
        b"%c: &%c [*%c, *%c, *%c, *%c, *%c, *%c, *%c, *%c, *%c]\n" % ((ord("b") + i,) * 2 + (ord("a") + i,) * 9)
        for i in range(8)) + b"screens: *i\n"),
}


@pytest.fixture
def broken(raced):
    def make(body: bytes):
        repo, victims, project = raced
        (repo / ".moshpit" / "design" / "v1" / "screens.yaml").write_bytes(body)
        return repo, project
    return make


@pytest.mark.parametrize("name", list(UNPARSABLE))
def test_a_screens_yaml_that_does_not_parse_is_no_screens_for_every_reader(broken, conn_of, name):
    repo, project = broken(UNPARSABLE[name])
    assert design.read_screens(repo, 1) == []
    out = design.get_design(conn_of, project)
    assert out["versions"][0]["screens"] == [] and out["current"] == 1


@pytest.mark.parametrize("name", [n for n in UNPARSABLE if n != "alias bomb"])
def test_rerender_and_write_mockup_answer_422_for_a_screens_yaml_that_does_not_parse(broken, conn_of, name):
    repo, project = broken(UNPARSABLE[name])
    for call in (lambda: design.rerender(conn_of, None, project, 1, actor_id="t"),
                 lambda: design.write_mockup(conn_of, None, project, "b", "<p>b</p>", actor_type="agent", actor_id="t")):
        with pytest.raises(GateError) as err:
            call()
        assert err.value.status == 422 and err.value.code == "UNSAFE_DESIGN_PATH" and len(str(err.value)) < 200
    assert not (repo / ".moshpit" / "design" / "v1" / "b.html").exists()


# every design write that cannot be done is a 422 with names only ---------------------------------------------

@pytest.mark.parametrize("shape", ["folder", "fifo"])
@pytest.mark.parametrize("site", ["a.html", "screens.yaml", "accepted"])
def test_a_folder_or_fifo_at_a_written_name_is_a_422_not_a_500(raced, conn_of, tmp_path, site, shape):
    repo, victims, project = raced
    folder = repo / ".moshpit" / "design" / ("v1" if site != "accepted" else "")
    target = folder / site
    if target.exists():
        target.unlink()
    target.mkdir() if shape == "folder" else os.mkfifo(target)
    call = (lambda: design.write_accepted(conn_of, project)) if site == "accepted" else (
        lambda: design.write_mockup(conn_of, None, project, "a" if site == "a.html" else "b", "<p>x</p>",
                                    actor_type="agent", actor_id="t"))
    if (site, shape) == ("a.html", "fifo"):  # a FIFO is replaced by name, never written through
        call()
        assert target.is_file() and victims_kept(victims)
        return
    with pytest.raises(GateError) as err:
        call()
    assert err.value.status == 422 and err.value.code in ("UNSAFE_DESIGN_PATH", "ACCEPTED_UNREADABLE")
    assert str(tmp_path) not in str(err.value) and victims_kept(victims)


@pytest.mark.parametrize("name", ["a.png", "a.phone.png"])
@pytest.mark.parametrize("shape", ["folder", "fifo"])
def test_a_folder_or_fifo_at_a_picture_name_is_a_warning_or_replaced_not_a_500(raced, conn_of, name, shape):
    """A folder at the picture name cannot be replaced: a render warning. A FIFO is replaced by name."""
    repo, _, project = raced
    target = repo / ".moshpit" / "design" / "v1" / name
    target.mkdir() if shape == "folder" else os.mkfifo(target)
    out = design.write_mockup(conn_of, None, project, "a", "<p>x</p>", actor_type="agent", actor_id="t")
    assert out["rendered"] is (shape == "fifo") and (out["warning"] is None) is (shape == "fifo")
    assert target.is_file() is (shape == "fifo")


def failing_write(monkeypatch, name: str) -> None:
    """The writer fails with an OSError for one name only (what a full disk or a permission does there). The folder
    and FIFO rows above are caught earlier, so they never reach the write of screens.yaml or accepted."""
    real = design.write_bytes_under

    def write(root, parts, n, data):
        if n == name:
            raise OSError(28, "No space left on device", str(root))
        real(root, parts, n, data)

    monkeypatch.setattr(design, "write_bytes_under", write)


@pytest.mark.parametrize("site", ["screens.yaml", "accepted", "a.html"])
def test_an_oserror_from_a_design_write_is_a_422_with_no_path(raced, conn_of, tmp_path, monkeypatch, site):
    repo, victims, project = raced
    failing_write(monkeypatch, site)
    with pytest.raises(GateError) as err:
        if site == "accepted":
            design.write_accepted(conn_of, project)
        else:
            design.write_mockup(conn_of, None, project, "a", "<p>b</p>", actor_type="agent", actor_id="t")
    assert err.value.status == 422 and err.value.code == "UNSAFE_DESIGN_PATH"
    assert str(tmp_path) not in str(err.value)


def test_next_version_answers_422_for_an_oserror_and_leaves_no_half_version_in_git(raced, conn_of, tmp_path, monkeypatch):
    repo, victims, project = raced
    failing_write(monkeypatch, "a.html")
    with pytest.raises(GateError) as err:
        design.next_version(conn_of, None, project, actor_id="t")
    assert err.value.status == 422 and err.value.code == "UNSAFE_DESIGN_PATH" and str(tmp_path) not in str(err.value)
    assert "Design v2" not in subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True,
                                             text=True).stdout


@pytest.mark.parametrize("swap", ["vanishes", "becomes a link", "becomes a FIFO"])
def test_next_version_skips_a_file_that_changes_between_the_listing_and_the_read(raced, conn_of, monkeypatch, swap):
    """The listing is a snapshot. A file an agent removes or swaps for a link or FIFO afterwards is left out of the
    copy; the others are copied, and nothing behind the link is read."""
    repo, victims, project = raced
    folder = repo / ".moshpit" / "design" / "v1"
    (folder / "a.png").write_bytes(b"PNGDATA")
    (victims / "secret.txt").write_bytes(b"VICTIMSECRET")
    real = design.read_bytes_under

    def read(root, parts, name, **kw):
        if name == "a.png":
            (folder / name).unlink()
            if swap == "becomes a link":
                (folder / name).symlink_to(victims / "secret.txt")
            elif swap == "becomes a FIFO":
                os.mkfifo(folder / name)
        return real(root, parts, name, **kw)

    monkeypatch.setattr(design, "read_bytes_under", read)
    assert design.next_version(conn_of, None, project, actor_id="t") == 2
    new = repo / ".moshpit" / "design" / "v2"
    assert sorted(p.name for p in new.iterdir()) == ["a.html", "screens.yaml"]
    assert "VICTIMSECRET" not in committed_text(repo)


def test_write_accepted_does_not_compare_against_the_bytes_behind_a_link(raced, conn_of, monkeypatch):
    """The compare with HEAD reads through the no-follow walk. A link raced in at `accepted` after the text read is
    refused, and is not taken for the committed file."""
    repo, victims, project = raced
    accepted = repo / ".moshpit" / "design" / "accepted"
    accepted.write_text("1\n")
    for args in (("add", "."), ("commit", "-q", "-m", "accept")):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                       capture_output=True)
    accepted.unlink()
    (victims / "accepted").write_bytes(b"1\n")  # the same bytes as HEAD holds
    accepted.symlink_to(victims / "accepted")
    monkeypatch.setattr(design, "read_text_safe", lambda *a, **k: "1\n")  # the race: the text read saw a plain file
    with pytest.raises(GateError) as err:
        design.write_accepted(conn_of, project)
    assert err.value.status == 422 and err.value.code == "ACCEPTED_UNREADABLE"


# untrusted YAML fields never reach an answer unbounded --------------------------------------------------------

def bomb(levels: int = 5) -> str:
    """An anchor chain that is a few lines of YAML and 9**levels values once something walks it."""
    lines = ["a: &a [x, x, x, x, x, x, x, x, x]"]
    for i in range(1, levels):
        prev, cur = chr(ord("a") + i - 1), chr(ord("a") + i)
        lines.append(f"{cur}: &{cur} [{', '.join('*' + prev for _ in range(9))}]")
    return "\n".join(lines) + f"\n_last: *{chr(ord('a') + levels - 1)}\n"


def entry(**extra) -> str:
    base = {"id": "a", "file": "a.html", "png": "a.png", "phone_png": "a.phone.png", **extra}
    return "- {" + ", ".join(f"{k}: {v}" for k, v in base.items()) + "}\n"


LAST = f"*{chr(ord('a') + 4)}"
UNTRUSTED = {
    "bomb in the title": bomb() + "screens:\n" + entry(title=LAST),
    "bomb in an extra key": bomb() + "screens:\n" + entry(title="T", extra=LAST),
    "title is a list": "screens:\n" + entry(title="[1, 2]"),
    "title is a mapping": "screens:\n" + entry(title="{k: v}"),
    "title is a number": "screens:\n" + entry(title="7"),
    "title is too long": "screens:\n" + entry(title="'" + "t" * 201 + "'"),
    "extra key of any value": "screens:\n" + entry(title="T", note="'" + "n" * 5000 + "'"),
}


@pytest.mark.parametrize("name", list(UNTRUSTED))
def test_a_screen_entry_carries_known_keys_and_a_short_text_title_only(raced, conn_of, name):
    repo, _, project = raced
    yaml_with(repo, UNTRUSTED[name])
    shown = design.get_design(conn_of, project)["versions"][0]["screens"]
    assert len(shown) == 1 and shown[0]["id"] == "a"
    assert set(shown[0]) == {"id", "title", "file", "png", "phone_png", "png_url", "phone_png_url", "html_url"}
    assert isinstance(shown[0]["title"], str) and len(shown[0]["title"]) <= 200
    assert len(json.dumps(shown)) < 2_000  # small, whatever the file held
    if name == "extra key of any value":
        assert shown[0]["title"] == "T"
    design.write_mockup(conn_of, None, project, "a", "<p>x</p>", actor_type="agent", actor_id="t")  # carries the title on
    written = (repo / ".moshpit" / "design" / "v1" / "screens.yaml").read_text()
    assert len(written) < 2_000 and "note" not in written and "extra" not in written
