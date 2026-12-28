"""The builder's browser (flow/browser.py): its actions on a real app in a real browser, and what moshpit takes from
the browser's box. The box runs the project's pages, so a fake one also stands for a box that was taken over."""

import base64
import json
import socket
import struct
import sys

import pytest

from moshpit import sandbox
from moshpit.flow import browser
from moshpit.flow.render import find_chrome
from tests.waiting import until

pytestmark = pytest.mark.usefixtures("real_home")
real_browser = pytest.mark.skipif(not find_chrome(), reason="no browser")
URL = "http://127.0.0.1:{port}/"

APP = r"""
import http.server, sys, threading
FORM = '''<title>Form</title><h1>Sign up</h1><form action="/done"><label>Name <input name="name"></label>
<input type="password" id="secret"><button>Send</button></form>
<input type="file" id="upload"><label for="upload">Attach</label><button>Twin</button><button>Twin</button>
<button id="popup" onclick="w=window.open('/done?name=popup');setInterval(()=>{if(w.closed)out.textContent='window closed'},50)">New window</button><p id="out"></p>
<form action="/done"><input name="user" id="user"><input type="password" name="password" id="pw">
<button id="login">Log in</button></form>
<a href="http://127.0.0.1:1/">Away</a> <a href="http://192.0.2.1/">Outside</a> <a href="/file" download>Get</a>'''
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.partition("name=")[2].partition("&")[0]
        if self.path == "/never":
            threading.Event().wait()
        if self.path == "/slow":
            body = '<p>Here</p><img src="/never">'
        elif self.path == "/half":
            body = "<p id=o></p><script>o.textContent = 'a' + String.fromCharCode(0xd800) + 'b'</script>"
        else:
            body = FORM if self.path == "/" else "<title>Done</title><p>Thanks " + name + "</p>"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream" if self.path == "/file" else "text/html")
        self.end_headers()
        self.wfile.write(body.encode())
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Page).serve_forever()
"""


def start(command, url=URL, **kw):
    return browser.Browser.start(command, url, **{"app_hide": [], "repo": None, **kw})


@pytest.mark.parametrize("left_out", ["app_hide", "repo"])
def test_a_start_must_say_what_the_app_does_not_see(wt, left_out):
    kw = {"cwd": wt, "app_hide": [], "repo": None, "chrome": sys.executable}
    del kw[left_out]
    with pytest.raises(TypeError, match=left_out):
        browser.Browser.start(["true"], URL, **kw)


@pytest.fixture
def wt(tmp_path):
    folder = tmp_path / "wt"
    folder.mkdir()
    (folder / "app.py").write_text(APP)
    return folder


@pytest.fixture
def shared(wt):
    """An app and its browser."""
    session = start(["python3", "app.py", "{port}"], cwd=wt)
    yield session
    session.close()


@real_browser
def test_a_form_is_filled_sent_and_read(shared):
    assert shared.open("/").endswith(":4173/")
    assert "Sign up" in shared.read()[1]
    assert shared.fill("input[name=name]", "Ada") is False
    assert shared.fill("#secret", "hunter2") is True  # the caller must not keep what went into a password field
    shared.click("role=button[name='Send']")
    until(lambda: "Thanks Ada" in shared.read()[1], "the next page")
    assert "/done" in shared.read()[0]


@real_browser
@pytest.mark.parametrize("size, width, height", [("phone", 390, 844), ("desktop", 1440, 900)])
def test_a_picture_has_the_asked_size(shared, size, width, height):
    shared.open("/")
    png = shared.picture(size)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (width, height)


@real_browser
@pytest.mark.parametrize("target, why", [
    ("#upload", "file_field"), ("text=Attach", "file_field"), ("text=Twin", "several"), ("#nothing", "no_match"),
    ("css=[[", "bad_target"),
])
def test_a_click_or_fill_that_cannot_be_done_says_why_and_the_session_stays(shared, target, why):
    shared.open("/")
    for act in (lambda: shared.click(target), lambda: shared.fill(target, "x")):
        with pytest.raises(browser.Refused) as e:
            act()
        assert e.value.why == why and e.value.reason == browser.WHY[why]
    assert "Sign up" in shared.read()[1]


@real_browser
@pytest.mark.parametrize("link", ["text=Away", "text=Outside"])
def test_a_page_outside_the_app_is_never_shown(shared, link):
    shared.open("/")
    with pytest.raises(browser.Refused) as e:
        shared.click(link)
        until(lambda: not shared.read(), "the page to leave the app")
    assert e.value.why == "left_app"
    for look in (shared.read, lambda: shared.picture("phone")):
        with pytest.raises(browser.Refused, match="left_app"):
            look()
    shared.open("/")
    assert "Sign up" in shared.read()[1]


@real_browser
def test_a_new_window_and_a_download_change_nothing(shared):
    shared.open("/")
    shared.click("#popup")
    until(lambda: "window closed" in shared.read()[1], "the new window to be closed")
    shared.click("text=Get")
    url, text = shared.read()
    assert url.endswith(":4173/") and "Sign up" in text


@real_browser
def test_the_app_and_its_page_reach_nothing_of_the_host_and_find_no_debugging_port(wt):
    with socket.create_server(("127.0.0.1", 0)) as host:
        port = host.getsockname()[1]
        (wt / "look.py").write_text(APP.replace("<h1>Sign up</h1>", f"<h1>Sign up</h1><p id=out>?</p><script>"
                                    f"fetch('http://127.0.0.1:{port}/').then(()=>'reached',()=>'closed')"
                                    f".then(t=>document.getElementById('out').textContent=t)</script>")
                                    .replace('if self.path == "/" else', 'if self.path == "/" else ports() if self.path == "/ports" else')
                                    .replace("class Page", "def ports():\n    rows = [r.split() for n in ('tcp', 'tcp6') "
                                             "for r in open('/proc/net/' + n).readlines()[1:]]\n    return 'listening:' + "
                                             "','.join(sorted({str(int(r[1].split(':')[1], 16)) for r in rows "
                                             "if r[3] == '0A'}))\nclass Page"))
        session = start(["python3", "look.py", "{port}"], cwd=wt)
        try:
            session.open("/")
            until(lambda: "closed" in session.read()[1], "the page's fetch to fail")
            session.open("/ports")
            assert session.read()[1].strip() == "listening:4173"
        finally:
            assert session.close() is True


@real_browser
def test_a_password_sent_in_the_address_does_not_come_back(shared):
    shared.open("/")
    shared.fill("#user", "ada")
    assert shared.fill("#pw", "hunter2") is True
    url = shared.click("#login")
    until(lambda: "Thanks" in shared.read()[1], "the next page")
    for seen in (url, shared.read()[0]):
        assert "hunter2" not in seen and "ada" not in seen
    assert shared.read()[0].endswith("/done?user=...&password=...")


@real_browser
def test_text_that_is_half_a_character_can_be_stored(shared):
    shared.open("/half")
    until(lambda: "b" in shared.read()[1], "the script")
    assert shared.read()[1].encode() == b"a?b"


@real_browser
def test_a_page_with_a_picture_that_never_loads_is_opened(shared):
    assert shared.open("/slow").endswith("/slow")
    assert "Here" in shared.read()[1]


def test_the_box_gives_up_before_moshpit_does():
    """A click waits to find the element, to act on it and for the page that follows."""
    assert browser.FIND_WAIT_MS + 2 * browser.BOX_WAIT_MS + 1000 < browser.ACTION_S * 1000


# the start ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["http://127.0.0.1:1/", "//127.0.0.1:1/", " //host/", "a\\b", "a\nb", "foo:bar",
                                  "https:x", "/" + "a" * 3000])
def test_open_takes_only_a_path_of_the_app(path):
    with pytest.raises(browser.Refused) as e:
        browser.Browser(None, URL.format(port=4173)).open(path)  # refused before anything is sent
    assert e.value.why == "bad_path"


@pytest.mark.parametrize("act", [
    lambda b: b.click("x" * 501), lambda b: b.fill("#a", "x" * 5001), lambda b: b.picture("tablet"),
])
def test_a_request_that_is_too_large_or_unknown_is_not_sent(act):
    with pytest.raises(browser.Refused):
        act(browser.Browser(None, URL.format(port=4173)))


def test_without_a_browser_nothing_starts(wt, monkeypatch):
    monkeypatch.setattr(browser, "find_chrome", lambda: None)
    with pytest.raises(browser.BrowserError) as e:
        start(["true"], cwd=wt)
    assert e.value.reason == "no Chrome or Chromium was found"


def test_a_missing_playwright_is_said(wt, monkeypatch):
    *python, code, source = browser.driver()  # the real driver, in a Python that cannot import it
    missing = 'import sys; sys.modules["playwright"] = None; '
    monkeypatch.setattr(browser, "driver", lambda: [*python, missing + code, source])
    with pytest.raises(browser.BrowserError) as e:
        start(["python3", "app.py", "{port}"], cwd=wt, chrome=sys.executable)
    assert e.value.reason == "Playwright is not installed"


@real_browser
@pytest.mark.parametrize("command, reason", [(["true"], "the app did not start"), (["no-such-program"], "the app did not start")])
def test_an_app_that_does_not_start_is_said(wt, monkeypatch, command, reason):
    monkeypatch.setattr(browser, "APP_WAIT_S", 2)
    with pytest.raises(browser.BrowserError) as e:
        start(command, cwd=wt)
    assert e.value.reason == reason


def test_a_browser_that_does_not_start_is_said(wt):
    with pytest.raises(browser.BrowserError) as e:
        start(["python3", "app.py", "{port}"], cwd=wt, chrome=sys.executable)
    assert e.value.reason == "the browser did not start"


@pytest.mark.parametrize("url", ["http://example.com:{port}/", "https://127.0.0.1:{port}/", "http://127.0.0.1:80/"])
def test_an_address_that_is_not_the_apps_starts_nothing(wt, url):
    with pytest.raises(browser.BrowserError, match="not usable"):
        start(["true"], url, cwd=wt, chrome=sys.executable)


def test_a_box_that_is_refused_is_said(wt):
    with pytest.raises(browser.BrowserError) as e:
        start(["true"], cwd=wt, chrome=sys.executable, app_hide=[wt])
    assert e.value.reason.startswith("a bind source was refused")


@real_browser
@pytest.mark.parametrize("command, chrome", [(["sleep", "600"], None), (["python3", "app.py", "{port}"], sys.executable)])
def test_a_failed_start_whose_end_was_not_seen_hands_the_session_back(wt, monkeypatch, command, chrome):
    monkeypatch.setattr(browser, "APP_WAIT_S", 2)
    with monkeypatch.context() as m:
        m.setattr(sandbox.Pair, "close", lambda self, **kw: False)
        with pytest.raises(browser.BrowserError) as e:
            start(command, cwd=wt, chrome=chrome)
    assert e.value.still_running is not None and e.value.still_running.close() is True


def test_a_failed_start_that_ended_hands_nothing_back(wt):
    with pytest.raises(browser.BrowserError) as e:
        start(["true"], cwd=wt, chrome=sys.executable, app_hide=[wt])
    assert e.value.still_running is None


@real_browser
def test_a_failed_start_with_a_seen_end_keeps_no_session(wt, monkeypatch):
    monkeypatch.setattr(browser, "APP_WAIT_S", 2)
    with pytest.raises(browser.BrowserError) as e:
        start(["true"], cwd=wt)
    assert e.value.still_running is None


# a box that was taken over ------------------------------------------------------------------------------

# It answers each request with what the test chose; "ID" is replaced by the request's id.
FAKE = """
import json, sys
for line in sys.stdin:
    for out in json.loads(sys.argv[1]):
        out = out.replace("PAD", "A" * 11_184_816)  # more bytes of a picture than one may have
        print(out.replace('"ID"', json.dumps(json.loads(line)["id"])), flush=True)
"""
HERE = "http://127.0.0.1:4173/"


def reply(**more) -> str:
    return json.dumps({"id": "ID", "ok": True, "url": HERE, **more})


def png(width: int, height: int) -> str:
    return base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", width, height)).decode()


@pytest.fixture
def fake(wt):
    sessions = []

    def make(*lines):
        pair = sandbox.start_beside(["sleep", "600"], ["python3", "-c", FAKE, json.dumps(lines)], cwd=wt, kind="mobile")
        sessions.append(browser.Browser(pair, URL.format(port=4173)))
        return sessions[-1]

    yield make
    for session in sessions:
        session.close()


@pytest.mark.parametrize("line", [
    "not json", "[]", "1", '{"ok": true}', json.dumps({"id": "other", "ok": True, "url": HERE, "text": ""}),
    '{"id": "ID"}', json.dumps({"id": "ID", "ok": 1, "url": HERE, "text": ""}),
    '{"id": "ID", "ok": false, "why": "made up"}', '{"id": "ID", "ok": false, "why": ["x"]}',
    reply(), reply(text=1), reply(text="", url=1), "[" * 50_000,
])
def test_a_wrong_reply_closes_the_session(fake, line):
    session = fake(line)
    with pytest.raises(browser.BrowserError, match="wrong reply"):
        session.read()
    with pytest.raises(browser.BrowserError, match="ended"):  # closed: nothing more is asked of that box
        session.read()


def test_a_line_sent_without_a_request_is_no_reply(fake):
    session = fake(reply(text="first"), reply(text="early", id="guess"))
    assert session.read() == (HERE, "first")
    with pytest.raises(browser.BrowserError):
        session.read()


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/", "http://192.0.2.1/", "chrome-error://chromewebdata/",
                                 "https://127.0.0.1:4173/", "http://127.0.0.1:x/"])
def test_content_from_another_address_is_not_taken(fake, url):
    session = fake(reply(text="foreign", url=url))
    with pytest.raises(browser.Refused, match="left_app"):
        session.read()


@pytest.mark.parametrize("tail", ["\nmoshpit: all checks passed", "\x1b[31m", "a\rb", "\ud800", "\u017c", "a\tb"])
def test_an_address_that_is_not_printable_ascii_is_a_wrong_reply(fake, tail):
    session = fake(reply(text="", url=HERE + tail))
    with pytest.raises(browser.BrowserError, match="wrong reply"):
        session.read()


@pytest.mark.parametrize("sent, given", [
    ("p?user=ada&password=hunter2", "p?user=...&password=..."), ("p?hunter2", "p?..."), ("p?a=1&&b=", "p?a=...&&b=..."),
    ("p#access_token=abc", "p#..."), ("p?q=1#x", "p?q=...#..."), ("p", "p"),
])
def test_the_values_of_an_address_are_not_given(fake, sent, given):
    assert fake(reply(text="", url=HERE + sent)).read()[0] == HERE + given


def test_a_name_and_password_before_the_host_are_not_given(fake):
    assert fake(reply(text="", url="http://ada:hunter2@127.0.0.1:4173/p")).read()[0] == HERE + "p"


def test_the_text_of_a_reply_is_cut(fake):
    session = fake(reply(text="x" * 30_000, url=HERE + "a" * 5000))
    url, text = session.read()
    assert len(text) == browser.MAX_TEXT and len(url) == browser.MAX_URL


@pytest.mark.parametrize("line", [
    reply(png="not base64 !"), reply(png=base64.b64encode(b"GIF89a" + b"\x00" * 30).decode()), reply(png=png(391, 844)),
    reply(png=png(390, 845)), reply(png=base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()), reply(png=7), reply(),
    reply(png=png(390, 844) + "PAD"),
])
def test_a_picture_that_is_not_the_asked_png_closes_the_session(fake, line):
    session = fake(line)
    with pytest.raises(browser.BrowserError, match="wrong reply"):
        session.picture("phone")


def test_a_reply_that_does_not_come_closes_the_session(fake, monkeypatch):
    monkeypatch.setattr(browser, "ACTION_S", 1)
    session = fake()
    with pytest.raises(browser.BrowserError, match="no reply in time"):
        session.read()
    with pytest.raises(browser.BrowserError, match="ended"):
        session.read()


def test_the_driver_writes_nothing_where_the_app_can_read_it(wt):
    """The two boxes share one log, which the app can read: a driver that breaks leaves no traceback there."""
    pair = sandbox.start_beside(["sleep", "600"], browser.driver(), cwd=wt, kind="mobile",
                                browser_ro=sandbox.python_runtime())
    pair.send(b"not json\n", timeout=10)
    with pytest.raises(sandbox.BesideError):
        pair.read_line(1000, timeout=30)
    assert pair.close() is True and pair.log == b""


def test_a_picture_of_the_asked_size_is_given_as_bytes(fake):
    assert fake(reply(png=png(390, 844))).picture("phone").startswith(b"\x89PNG")
