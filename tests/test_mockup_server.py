"""The loopback server for one render: it serves one folder, with the mockup CSP, and nothing outside it."""

import os
import socket
import struct
import threading
import zlib
from pathlib import Path
from urllib.request import urlopen

import pytest

from moshpit.flow import render
from moshpit.flow.mockup_server import MOCKUP_CSP, ServerError, resolve_request, serve_folder


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "design"
    (root / "sub").mkdir(parents=True)
    (root / "a.html").write_text("<p>ok</p>")
    (root / "sub" / "b.css").write_text("p{}")
    (tmp_path / "secret.txt").write_text("OUTSIDE")
    (root / "link.txt").symlink_to(tmp_path / "secret.txt")
    (root / "linkdir").symlink_to(tmp_path)
    os.mkfifo(root / "pipe.txt")
    return root


def raw_get(base: str, target: str, method: str = "GET") -> tuple[int, bytes, str]:
    """A request with the target exactly as given: urllib and Chrome would tidy a `..` away first."""
    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(f"{method} {target} HTTP/1.0\r\nHost: x\r\n\r\n".encode())
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), body, head.decode("latin-1")


@pytest.mark.parametrize("target", [
    "/../secret.txt", "/sub/../../secret.txt", "/%2e%2e/secret.txt", "/%2E%2E/secret.txt", "/sub/%2e%2e/%2e%2e/secret.txt",
    "/..%2fsecret.txt", "/%252e%252e/secret.txt", "/..%5csecret.txt", "/sub/..\\..\\secret.txt", "//etc/hostname",
    "/etc/../etc/hostname", "/%2fetc/hostname", "/a.html%00.png", "/link.txt", "/linkdir/secret.txt", "/pipe.txt",
    "/sub", "/sub/", "/", "/missing.html", "/.env", "/./a.html", "/sub//b.css", "file:///etc/hostname",
    "http://evil.example/a.html", "a.html",
])
def test_a_request_outside_the_folder_gets_404_and_no_content(folder, target):
    with serve_folder(folder) as base:
        status, body, head = raw_get(base, target)
    assert status == 404 and b"OUTSIDE" not in body and b"root:" not in body
    assert MOCKUP_CSP in head  # the error answer carries the policy too


@pytest.mark.parametrize("target", ["/a.html", "/sub/b.css", "/a.html?x=1", "/%61.html"])
def test_a_plain_request_inside_the_folder_is_served_with_the_csp(folder, target):
    with serve_folder(folder) as base:
        status, body, head = raw_get(base, target)
    assert status == 200 and body
    assert f"Content-Security-Policy: {MOCKUP_CSP}" in head and "nosniff" in head


def test_head_has_no_body_and_other_methods_are_refused(folder):
    with serve_folder(folder) as base:
        status, body, _ = raw_get(base, "/a.html", "HEAD")
        assert status == 200 and body == b""
        for m in ("POST", "PUT", "DELETE"):
            assert raw_get(base, "/a.html", m)[0] == 405


def test_resolve_request_keeps_every_answer_inside_the_root(folder):
    assert resolve_request(folder, "/a.html") == folder / "a.html"
    assert resolve_request(folder, "/sub/b.css") == folder / "sub" / "b.css"
    assert resolve_request(folder, "/linkdir/x.txt") is None


def test_the_server_binds_loopback_only_and_stops_after_the_block(folder):
    with serve_folder(folder) as base:
        assert base.startswith("http://127.0.0.1:") and not base.endswith(":0")
        assert urlopen(f"{base}/a.html", timeout=5).status == 200
    with pytest.raises(OSError):
        urlopen(f"{base}/a.html", timeout=2)


def test_the_server_stops_when_the_block_fails(folder):
    seen = {}
    with pytest.raises(RuntimeError):
        with serve_folder(folder) as base:
            seen["base"] = base
            raise RuntimeError("boom")
    with pytest.raises(OSError):
        urlopen(f"{seen['base']}/a.html", timeout=2)
    assert threading.active_count() < 50


def test_a_server_that_cannot_start_fails_the_render_without_a_host_path(tmp_path, monkeypatch):
    def broken(root):
        raise ServerError("the local render server could not start")

    monkeypatch.setattr(render, "serve_folder", broken)
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    html = tmp_path / "a.html"
    html.write_text("<p/>")
    with pytest.raises(render.RenderError) as err:
        render.render_png(html, tmp_path / "a.png")
    assert str(tmp_path) not in str(err.value) and "could not start" in str(err.value)


def test_the_render_stops_the_server_when_chrome_times_out(tmp_path, monkeypatch):
    fake = tmp_path / "chrome"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    monkeypatch.setattr(render, "TIMEOUT_S", 1)
    urls = []
    real = render.serve_folder

    def spy(root):
        cm = real(root)

        class Wrap:
            def __enter__(self):
                urls.append(cm.__enter__())
                return urls[-1]

            def __exit__(self, *a):
                return cm.__exit__(*a)
        return Wrap()

    monkeypatch.setattr(render, "serve_folder", spy)
    html = tmp_path / "a.html"
    html.write_text("<p/>")
    with pytest.raises(render.RenderError, match="timed out"):
        render.render_png(html, tmp_path / "a.png")
    with pytest.raises(OSError):
        urlopen(f"{urls[0]}/a.html", timeout=2)


def test_the_render_refuses_a_file_name_that_is_not_plain(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_CHROME", "/bin/true")
    html = tmp_path / "a b#.html"
    html.write_text("<p/>")
    with pytest.raises(render.RenderError, match="plain name"):
        render.render_png(html, tmp_path / "a.png")


# The real Chrome ----------------------------------------------------------------------------

CANARY = (255, 0, 255)  # magenta: no other colour on these pages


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


@pytest.mark.skipif(render.find_chrome() is None, reason="no Chrome or Chromium")
def test_a_mockup_cannot_draw_a_file_from_disk_into_the_picture(tmp_path):
    """The canary is a page that is solid magenta. The mockup tries every way to show it, or /etc/hostname, from
    the disk: frames, an image, a script. Before the fix (file:// origin) the frames load it."""
    canary = tmp_path / "canary.html"
    canary.write_text('<body style="margin:0;background:#ff00ff"><div style="height:100vh;background:#ff00ff"></div>')
    (tmp_path / ".env").write_text("CANARY=1")
    design = tmp_path / "a" / "b" / "design"
    design.mkdir(parents=True)
    (design / "ok.html").write_text('<body style="margin:0;background:#ff00ff">')  # the detector sees magenta
    (design / "evil.html").write_text(f"""<body style="margin:0;background:#fff">
<iframe src="/etc/hostname" style="width:300px;height:100px"></iframe>
<iframe src="../../../.env" style="width:300px;height:100px"></iframe>
<iframe src="../../../canary.html" style="width:300px;height:300px"></iframe>
<iframe src="/{canary.relative_to('/')}" style="width:300px;height:300px"></iframe>
<iframe src="file://{canary}" style="width:300px;height:300px"></iframe>
<img src="file://{canary}" style="width:300px;height:300px">
<link rel="stylesheet" href="file://{canary}">
<script>
for (const u of ["file://{canary}", "../../../canary.html", "/{canary.relative_to('/')}"])
  fetch(u).then(r => r.text()).then(t => {{ document.body.style.background = "#ff00ff"; }}).catch(() => {{}});
</script>""")
    render.render_png(design / "ok.html", tmp_path / "ok.png")
    render.render_png(design / "evil.html", tmp_path / "evil.png")
    assert CANARY in pixels(tmp_path / "ok.png")
    assert CANARY not in pixels(tmp_path / "evil.png")


@pytest.mark.skipif(render.find_chrome() is None, reason="no Chrome or Chromium")
def test_a_mockup_still_renders_from_the_loopback_origin(tmp_path):
    (tmp_path / "m.html").write_text('<body style="margin:0;background:#00ff00">')
    render.render_png(tmp_path / "m.html", tmp_path / "m.png", (400, 300))
    assert (0, 255, 0) in pixels(tmp_path / "m.png")
