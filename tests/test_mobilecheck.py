"""Mobile by default. The findings logic runs in a real browser (skipped when there is none); the flow tests
fake the browser check."""

import contextlib
import functools
import http.server
import json
import sys
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
import yaml

from moshpit import audit
from moshpit.flow import mobilecheck, po
from moshpit.flow.render import find_chrome
from tests import command_store
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)
from tests.waiting import until

META = '<meta name="viewport" content="width=device-width, initial-scale=1">'
GOOD = f"<!doctype html><html><head>{META}<style>body{{margin:0;font-size:16px}}" \
       "a.b{display:inline-block;min-width:48px;min-height:48px}</style></head>" \
       "<body><p>Hello there</p><a class=b href='#'>Go</a><button style='min-width:48px;min-height:48px'>Ok</button></body></html>"
PAGES = {
    "/good": GOOD,
    "/wide": GOOD.replace("<p>", "<div style='width:700px;height:20px'>wide</div><p>"),
    "/small-button": GOOD.replace("<p>", "<button style='width:20px;height:20px'>x</button><p>"),
    "/tiny-text": GOOD.replace("<p>", "<p style='font-size:9px'>tiny</p><p>"),
    "/no-meta": GOOD.replace(META, ""),
    "/drawer": GOOD.replace("<p>", "<nav style='position:fixed;top:0;left:0;width:300px;height:100%;"
                            "transform:translateX(100vw)'><a href='#' style='display:block;width:300px;height:50px'>Menu</a>"
                            "</nav><p>"),
    "/table": GOOD.replace("<p>", "<div style='overflow-x:auto;width:100%'><table style='width:900px'><tr><td>a</td>"
                           "<td>b</td></tr></table></div><p>"),
    "/carousel": GOOD.replace("<p>", "<div style='overflow:hidden;width:100%'><div style='display:flex;width:1500px'>"
                              "<div style='width:500px'>one</div><div style='width:500px'>two</div></div></div><p>"),
    "/inline": GOOD.replace("<p>Hello there</p>", "<p>Read the <a href='#'>terms</a> and the <a href='#'>policy</a>"
                            " before you go on.</p>"),
    "/footer": GOOD.replace("</body>", "<footer style='display:flex;gap:30px;margin-top:80px'><a href='#' style='display:block;"
                            "min-width:60px;height:28px'>About</a><a href='#' style='display:block;min-width:60px;"
                            "height:28px'>Help</a></footer></body>"),
    "/icon": GOOD.replace("<p>", "<button style='width:20px;height:20px'>x</button><p>"),
    "/checkbox": GOOD.replace("<p>", "<label style='display:block;height:48px;width:200px'><input type=checkbox "
                              "style='width:16px;height:16px'> Remember me</label><p>"),
    "/empty": f"<!doctype html><html><head>{META}</head><body><div id=root></div></body></html>",
    "/script-error": GOOD.replace("</body>", "<script>throw new Error('boom')</script></body>"),
    "/hidden": GOOD.replace("<p>", "<a href='#' style='position:absolute;left:-9999px'>skip</a>"
                            "<button style='opacity:0;width:10px;height:10px'>x</button><p>"),
    "/clipped": GOOD.replace("<p>", "<div style='width:50px;overflow:hidden;white-space:nowrap'>a very long clipped line</div><p>"),
    "/drawer-abs": GOOD.replace("<p>", "<nav style='position:absolute;top:0;left:0;width:300px;height:100%;"
                                "transform:translateX(100vw)'><a href='#' style='display:block;width:300px;height:50px'>Menu</a>"
                                "</nav><p>"),
    "/drawer-open": GOOD.replace("<p>", "<nav style='position:fixed;top:0;left:0;width:120vw;height:100%'>"
                                 "<a href='#' style='display:block;width:300px;height:50px'>Menu</a></nav><p>"),
    "/abs-escape": GOOD.replace("<p>", "<div style='overflow:hidden;width:200px;height:50px'>"
                                "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-clipped": GOOD.replace("<p>", "<div style='position:relative;overflow:hidden;width:200px;height:50px'>"
                                 "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/nav-inline": GOOD.replace("<p>", "<nav><a href='#'>Home</a> <a href='#'>About</a> <a href='#'>Contact</a></nav><p>"),
    "/nav-big": GOOD.replace("<p>", "<nav><a href='#' style='display:inline-block;min-width:48px;min-height:48px'>Home</a>"
                             " <a href='#' style='display:inline-block;min-width:48px;min-height:48px'>About</a></nav><p>"),
    "/pushed-off": GOOD.replace("</head>", "<style>html,body{overflow-x:hidden}</style></head>").replace(
        "<p>", "<a href='#' class='s' style='display:block;margin-left:500px;width:60px;height:20px'>Lost</a>"
        "<a href='#' class='rm' style='display:block;position:relative;margin-left:500px;width:60px;height:20px'>Lost</a>"
        "<a href='#' class='rl' style='display:block;position:relative;left:500px;width:60px;height:20px'>Lost</a>"
        "<div class='rw' style='position:relative;margin-left:500px'>"
        "<a href='#' class='rc' style='display:block;width:60px;height:20px'>Lost</a></div><p>"),
    "/drawer-translate": GOOD.replace("<p>", "<nav style='position:static;width:300px;translate:100vw'>"
                                      "<a href='#' style='display:block;width:300px;height:20px'>Menu</a></nav><p>"),
    "/drawer-abs-plain": GOOD.replace("<p>", "<nav style='position:absolute;top:0;left:100vw;width:300px;height:100%'>"
                              "<a href='#' style='display:block;width:300px;height:50px'>Menu</a></nav><p>"),
    "/drawer-relative-transform": GOOD.replace("<p>", "<nav style='position:relative;width:300px;transform:translateX(100vw)'>"
                                                "<a href='#' style='display:block;width:300px;height:50px'>Menu</a></nav><p>"),
    "/drawer-relative-translate": GOOD.replace("<p>", "<nav style='position:relative;width:300px;translate:100vw'>"
                                               "<a href='#' style='display:block;width:300px;height:50px'>Menu</a></nav><p>"),
    "/abs-in-positioned": GOOD.replace("<p>", "<div style='overflow:hidden;width:200px;height:50px'><div style='position:relative'>"
                                       "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div></div><p>"),
    "/abs-in-transformed": GOOD.replace("<p>", "<div style='transform:translateX(0);overflow:hidden;width:200px;height:50px'>"
                                        "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-paint": GOOD.replace("<p>", "<div style='contain:paint;width:200px;height:50px'>"
                                  "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-filter": GOOD.replace("<p>", "<div style='filter:blur(0);overflow:hidden;width:200px;height:50px'>"
                             "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-backdrop": GOOD.replace("<p>", "<div style='backdrop-filter:blur(0);overflow:hidden;width:200px;height:50px'>"
                              "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-contain-layout": GOOD.replace("<p>", "<div style='contain:layout;overflow:hidden;width:200px;height:50px'>"
                               "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-will-change": GOOD.replace("<p>", "<div style='will-change:transform;overflow:hidden;width:200px;height:50px'>"
                            "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-perspective": GOOD.replace("<p>", "<div style='perspective:1px;overflow:hidden;width:200px;height:50px'>"
                             "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-scale": GOOD.replace("<p>", "<div style='scale:1.01;overflow:hidden;width:200px;height:50px'>"
                    "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-rotate": GOOD.replace("<p>", "<div style='rotate:0.5deg;overflow:hidden;width:200px;height:50px'>"
                    "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-preserve-3d": GOOD.replace("<p>", "<div style='transform-style:preserve-3d;overflow:hidden;width:200px;height:50px'>"
                                "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-content-visibility": GOOD.replace("<p>", "<div style='content-visibility:auto;width:200px;height:50px'>"
                                   "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-will-change-contain": GOOD.replace("<p>", "<div style='will-change:contain;overflow:hidden;width:200px;height:50px'>"
                                       "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-will-change-position": GOOD.replace("<p>", "<div style='will-change:position;overflow:hidden;width:200px;height:50px'>"
                                      "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-will-change-opacity": GOOD.replace("<p>", "<div style='will-change:opacity;overflow:hidden;width:200px;height:50px'>"
                                     "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-in-container-type": GOOD.replace("<p>", "<div style='container-type:inline-size;overflow:hidden;width:200px;height:50px'>"
                             "<div style='position:absolute;left:150px;width:300px;height:20px'>x</div></div><p>"),
    "/abs-svg-clipped": GOOD.replace("<p>", "<div style='position:relative;overflow:hidden;width:200px;height:50px'>"
                            "<svg style='position:absolute;left:150px;width:300px;height:20px'></svg></div><p>"),
    "/abs-svg-static-wrapper": GOOD.replace("<p>", "<div style='position:relative;overflow:hidden;width:200px;height:50px'>"
                                   "<div><svg style='position:absolute;left:150px;width:300px;height:20px'></svg></div></div><p>"),
    "/abs-math-clipped": GOOD.replace("<p>", "<div style='position:relative;overflow:hidden;width:200px;height:50px'>"
                         "<math style='position:absolute;left:150px;width:300px;height:20px'><mn>7</mn></math></div><p>"),
    "/abs-escape-svg": GOOD.replace("<p>", "<div style='overflow:hidden;width:200px;height:50px'>"
                        "<svg style='position:absolute;left:150px;width:300px;height:20px'></svg></div><p>"),
    # the svg carries a rect child: *:empty{display:none} would hide an empty svg and the page would pass
    # without probing; the rules hide any empty element, a style-proof probe must stay visible
    "/abs-svg-empty-rules": GOOD.replace("<style>", "<style>i:empty{display:none}"
                                         "*:empty{display:none !important}")
                               .replace("<p>", "<div style='position:relative;overflow:hidden;width:200px;height:50px'>"
                                "<svg style='position:absolute;left:150px;width:300px;height:20px'>"
                                "<rect width='300' height='20'></rect></svg></div><p>"),
    "/nav-row-div": GOOD.replace("<p>", "<div><a href='#'>Home</a> | <a href='#'>About</a> | <a href='#'>Contact</a></div><p>"),
    "/nav-prose": GOOD.replace("<p>", "<nav><p>Read our <a href='#'>guide</a> before you start.</p></nav><p>"),
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    for path, html in PAGES.items():
        (root / (path.strip("/") + ".html")).write_text(html)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield lambda name: f"http://127.0.0.1:{srv.server_address[1]}/{name}.html"
    srv.shutdown()


@pytest.fixture
def redirect_sites(tmp_path_factory):
    """Two servers. Both serve GOOD at /dest.html. The first (127.0.0.1) sends the browser to the second
    (127.0.0.2, a reachable host that is not 127.0.0.1 or localhost) in every way a page can: /go/<urlencoded url>
    is a 302; /meta is a meta refresh; /refresh answers with an HTTP Refresh header; /script redirects with a script;
    /round is a 302 to the second server, whose /return sends the browser back (there and back). /loopback-script
    redirects with a script to the first server's own /dest.html. /unreachable-script redirects with a script to a
    port nothing listens on, so the redirect cannot land. The pages are built at request time because the
    second server's port is only known once both servers are up."""
    root = tmp_path_factory.mktemp("redirect")
    (root / "dest.html").write_text(GOOD)
    addrs: dict[str, str] = {}

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a, **k):
            pass

        def _html(self, body: str, extra: dict | None = None):
            raw = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, location: str):
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()

        def do_GET(self):
            target = addrs["second"] + "/dest.html"
            if self.path.startswith("/go/"):
                self._redirect(unquote(self.path[len("/go/"):]))
            elif self.path == "/meta":
                self._html(GOOD.replace("</head>", f'<meta http-equiv="refresh" content="0; url={target}"></head>'))
            elif self.path == "/refresh":
                self._html(GOOD, {"Refresh": f"0; url={target}"})
            elif self.path == "/script":
                self._html(GOOD.replace("<p>Hello there</p>", f"<script>location.replace('{target}')</script><p>x</p>"))
            elif self.path == "/loopback-script":
                self._html(GOOD.replace("<p>Hello there</p>",
                                         f"<script>location.replace('{addrs['first']}/dest.html')</script><p>x</p>"))
            elif self.path == "/unreachable-script":
                self._html(GOOD.replace("<p>Hello there</p>",
                                        "<script>location.replace('http://127.0.0.2:1/')</script><p>x</p>"))
            elif self.path == "/round":
                self._redirect(addrs["second"] + "/return")
            elif self.path == "/return":
                self._redirect(addrs["first"] + "/dest.html")
            else:
                super().do_GET()

    servers = [http.server.ThreadingHTTPServer((host, 0), functools.partial(Handler, directory=str(root)))
               for host in ("127.0.0.1", "127.0.0.2")]
    addrs["first"] = f"http://{servers[0].server_address[0]}:{servers[0].server_address[1]}"
    addrs["second"] = f"http://{servers[1].server_address[0]}:{servers[1].server_address[1]}"
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield [addrs["first"], addrs["second"]]
    for srv in servers:
        srv.shutdown()


def kinds(res):
    return {f["kind"] for f in res["findings"]}


def check(site, name):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    return mobilecheck.check_pages([site(name)], "phone")


def test_a_good_page_has_no_findings(site):
    assert check(site, "good")["findings"] == []


@pytest.mark.parametrize("name,kind", [("wide", "horizontal-scroll"), ("wide", "past-right-edge"),
                                       ("small-button", "small-touch-target"), ("tiny-text", "small-text"),
                                       ("no-meta", "no-meta-viewport"), ("clipped", "clipped-text")])
def test_a_bad_page_is_found(site, name, kind):
    assert kind in kinds(check(site, name))


@pytest.mark.parametrize("name", ["drawer", "table", "carousel", "inline", "footer", "checkbox", "hidden",
                                  "abs-clipped", "nav-big",
                                  "abs-in-positioned", "abs-in-transformed", "abs-in-paint", "nav-prose",
                                  "abs-in-filter", "abs-in-backdrop", "abs-in-contain-layout",
                                  "abs-in-will-change", "abs-in-perspective", "abs-in-scale", "abs-in-rotate",
                                  "abs-in-preserve-3d", "abs-in-content-visibility",
                                  "abs-in-will-change-contain", "abs-in-will-change-position",
                                  "abs-svg-clipped", "abs-svg-static-wrapper", "abs-math-clipped",
                                  "abs-svg-empty-rules"])
def test_good_patterns_do_not_fail(site, name):
    assert check(site, name)["findings"] == []


@pytest.mark.parametrize("name", ["drawer-abs", "drawer-abs-plain", "drawer-translate",
                                  "drawer-relative-transform", "drawer-relative-translate"])
def test_a_closed_drawer_parked_off_the_screen_is_not_content_past_the_edge(site, name):
    """A drawer closed by transform is parked outside the screen: its links are not findings. The page can still
    scroll sideways into it, and that horizontal-scroll finding stays: it is a true defect of the page."""
    res = check(site, name)
    assert [f for f in res["findings"] if f["where"] != "html"] == []


def test_an_open_drawer_past_the_edge_is_still_found(site):
    assert "past-right-edge" in kinds(check(site, "drawer-open"))


@pytest.mark.parametrize("name", ["abs-escape", "abs-in-will-change-opacity", "abs-in-container-type",
                                  "abs-escape-svg"])
def test_an_absolute_child_that_escapes_a_static_box_is_found(site, name):
    """overflow:hidden on a static box does not clip an absolute child whose containing block is outside it.
    will-change:opacity and container-type:inline-size do not make the box the containing block.
    An absolute svg escaping a static clipping box is flagged the same way."""
    assert "past-right-edge" in kinds(check(site, name))


@pytest.mark.parametrize("name", ["nav-inline", "nav-row-div"])
def test_inline_nav_rows_are_checked(site, name):
    """A row of links is a row of targets, not prose with an inline link: the WCAG inline exception does not
    cover it."""
    assert "small-touch-target" in kinds(check(site, name))


def test_content_pushed_off_the_screen_is_not_taken_for_a_drawer(site):
    """Only a fixed, absolute or sticky box, or one with transform or translate, parked off the screen is a drawer.
    An in-flow box, static or relative, pushed off screen is lost content and is flagged."""
    res = check(site, "pushed-off")
    edges = {f["where"] for f in res["findings"] if f["kind"] == "past-right-edge"}
    touches = {f["where"] for f in res["findings"] if f["kind"] == "small-touch-target"}
    assert {"a.s", "a.rm", "a.rl", "a.rc"} <= edges
    assert {"a.s", "a.rm", "a.rl", "a.rc"} <= touches


def test_a_lone_small_icon_button_still_fails(site):
    assert "small-touch-target" in kinds(check(site, "icon"))


def test_the_touch_rules_do_not_run_at_desktop_width(site):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    assert mobilecheck.check_pages([site("small-button")], "desktop")["findings"] == []


def test_load_problems_are_findings_not_skips(site):
    r = check(site, "missing")                       # 404
    assert [f["kind"] for f in r["findings"]] == ["page-load-failed"] and "HTTP 404" in r["findings"][0]["detail"]
    assert "page-load-failed" in kinds(check(site, "script-error"))
    assert "empty-page" in kinds(check(site, "empty"))
    down = mobilecheck.check_pages(["http://127.0.0.1:1/"], "phone")
    assert down["findings"][0]["kind"] == "page-load-failed" and "page did not load" in down["findings"][0]["detail"]


@pytest.mark.parametrize("kind", ["302", "meta-refresh", "refresh-header", "script", "there-and-back",
                                  "unreachable-script"])
def test_a_redirect_to_another_host_is_a_finding(redirect_sites, kind):
    """A redirect of any kind that reaches another host is a finding, and the remote page is not checked: a 302,
    a meta refresh, an HTTP Refresh header, a script redirect, a chain that left loopback and came back, and a
    script redirect whose host cannot be reached (the redirect fails to land)."""
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    first, second = redirect_sites
    pages = {"302": f"{first}/go/{quote(second + '/dest.html', safe='')}", "meta-refresh": f"{first}/meta",
             "refresh-header": f"{first}/refresh", "script": f"{first}/script", "there-and-back": f"{first}/round",
             "unreachable-script": f"{first}/unreachable-script"}
    res = mobilecheck.check_pages([pages[kind]], "phone")
    assert [f["kind"] for f in res["findings"]] == ["offsite-redirect"]
    if kind == "unreachable-script":
        assert "could not be reached" in res["findings"][0]["detail"]  # page.url is chrome-error://, not the target
    else:
        assert "127.0.0.2" in res["findings"][0]["detail"]


def test_a_redirect_that_stays_on_loopback_is_not_a_finding(redirect_sites):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    first, _second = redirect_sites
    alias = first.replace("//127.0.0.1", "//localhost")
    res = mobilecheck.check_pages([f"{first}/go/{quote(alias + '/dest.html', safe='')}",
                                   f"{first}/loopback-script"], "phone")
    assert res["findings"] == []


def test_the_script_prints_json(site, capsys):
    pytest.importorskip("playwright")
    if not find_chrome():
        pytest.skip("no browser")
    assert mobilecheck.main(["--viewport", "tablet", site("good")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["size"] == [820, 1180] and out["findings"] == []


# flow: the merge check ---------------------------------------------------------------------------

def plan(role, owns="add.py"):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add function", "spec": "Context: a toy.\n\n1. add(1, 2) returns 3.",
         "tasks": [{"title": "Implement add()", "owns": [owns], "description": "Write add.py.", "role": role}]}]}]}


def to_review(f, role, owns="add.py"):
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    f.script.on[role] = builder({owns: GOOD_ADD})
    ids = f.plan_and_approve_specs(plan(role, owns))
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(ids[0], "review")
    f.until(lambda: f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "review")
    return ids[0]


def settings(f, **cfg):
    p = f.repo / ".moshpit" / "project.yaml"
    data = yaml.safe_load(p.read_text())
    data.update(cfg)
    p.write_text(yaml.safe_dump(data))
    run_git(f.repo, "add", ".moshpit")
    run_git(f.repo, "commit", "-q", "-m", "settings")
    f.ok(f.post("/sync"))
    with f.c.app.state.flow.conn() as c:
        command_store.accept(c)


CONFIG = {"mobile_check": {"start_command": "true", "url": "http://127.0.0.1:{port}/", "paths": ["/"]}}
FINDING = {"url": "http://x/", "kind": "horizontal-scroll", "where": "html", "detail": "page is 700px wide", "viewport": "phone"}


@pytest.fixture
def fake(monkeypatch):
    calls = []
    out = {"status": "pass", "message": "", "findings": []}

    def run_project(spec, worktree, repo=None, timeout=0):
        calls.append(spec)
        return out
    monkeypatch.setattr(mobilecheck, "run_project", run_project)
    return calls, out


def test_a_failing_mobile_check_fails_the_merge_check_of_a_frontend_task(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG)
    tid = to_review(f, "frontend-dev")
    out.update(status="fail", message="1 mobile finding(s)", findings=[FINDING])
    r = f.post(f"/tasks/{tid}/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK"
    assert "mobile check fails" in err["message"] and "horizontal-scroll" in err["message"] and "[phone]" in err["message"]
    assert not f.approvals("merge") and calls[0]["viewports"] == ["phone"]
    out.update(status="pass", findings=[])
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["gate"] == "merge"


def test_a_passing_mobile_check_is_never_the_final_approval(build_flow, fake):
    """The pass can still be forged from inside the sandbox, so a merge that went through it is never automatic:
    a person decides it, or the lead in an autonomous project (tests/test_lead_mobile_merge.py)."""
    from moshpit.gates import approvals
    f, (calls, _) = build_flow, fake
    settings(f, **CONFIG)
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert calls and gate["payload"]["mobile_checked"] is True
    assert gate["mode"] == "lead" and gate["status"] == "open"
    assert approvals.human_only("merge", gate["payload"])
    assert not approvals.human_only("merge", gate["payload"], autonomous=True)
    assert not approvals.human_only("merge", {"merged_with_main": "tests pass"})


def test_a_merge_without_a_mobile_check_does_not_claim_one(build_flow, fake):
    f, (_, _) = build_flow, fake
    tid = to_review(f, "backend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert "mobile_checked" not in gate["payload"]


def test_a_designer_or_a_task_owning_ui_files_is_a_frontend_task():
    assert mobilecheck.is_frontend({"role_id": "designer"})
    assert mobilecheck.is_frontend({"role_id": "backend-dev", "owns": json.dumps(["ui/src/App.tsx"])})
    assert mobilecheck.is_frontend({"role_id": "backend-dev", "owns": ["web"]})
    assert not mobilecheck.is_frontend({"role_id": "backend-dev", "owns": ["src/ui_helpers.py"]})


def test_a_backend_task_is_not_checked(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG)
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "backend-dev")
    assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["gate"] == "merge"
    assert calls == []


def test_no_config_is_a_warning_not_a_blocker(build_flow, fake):
    f, (calls, _) = build_flow, fake
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert calls == [] and any("not configured" in w for w in gate["payload"]["warnings"])


def test_no_browser_is_a_warning_not_a_failure(build_flow, monkeypatch):
    f = build_flow
    settings(f, **CONFIG)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: None)
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert gate["payload"]["warnings"] == ["mobile check skipped: no browser"]


DECISION = "### D-9: Desktop only?\n- Answer: Yes, an internal mobile-free tool, desktop only.\n- Kind: question\n"


def test_opt_out_with_a_live_decision_skips_the_check(build_flow, fake):
    f, (calls, out) = build_flow, fake
    (f.repo / ".moshpit" / "decisions.md").write_text(po.HEAD + "\n" + DECISION)
    settings(f, **CONFIG, mobile={"required": False, "decision": "D-9"})
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "frontend-dev")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert calls == [] and "warnings" not in gate["payload"]


def test_opt_out_without_a_valid_decision_is_ignored_and_audited(build_flow, fake):
    f, (calls, out) = build_flow, fake
    settings(f, **CONFIG, mobile={"required": False, "decision": "D-9"})  # D-9 does not exist
    out.update(status="fail", findings=[FINDING])
    tid = to_review(f, "frontend-dev")
    assert f.post(f"/tasks/{tid}/merge-request").status_code == 409
    assert len(calls) == 1
    assert "mobile opt-out ignored" in [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]


def test_opt_out_needs_a_decision_about_mobile_that_is_not_replaced(tmp_path, conn):
    repo = tmp_path / "pr"
    (repo / ".moshpit").mkdir(parents=True)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(repo),))
    conn.commit()
    project = {"id": "p", "repo_path": str(repo)}
    data = {"mobile": {"required": False, "decision": "D-9"}}
    dec = repo / ".moshpit" / "decisions.md"
    dec.write_text(po.HEAD + "\n" + DECISION.replace("mobile-free", "free").replace("Desktop only?", "Branches?")
                   .replace("desktop only", "keep them"))
    assert mobilecheck.opted_out(conn, project, data) is False  # does not mention mobile
    dec.write_text(po.HEAD + "\n" + DECISION + "- Replaced by: D-10\n")
    assert mobilecheck.opted_out(conn, project, data) is False  # replaced
    dec.write_text(po.HEAD + "\n" + DECISION)
    assert mobilecheck.opted_out(conn, project, data) is True
    assert mobilecheck.opted_out(conn, project, {"mobile": {"required": True}}) is False
    assert len([e for e in audit.list_events(conn, "p")[0] if e["action"] == "mobile opt-out ignored"]) == 2


# review fixes ------------------------------------------------------------------------------------

def test_stop_kills_a_server_that_ignores_sigterm(monkeypatch, tmp_path):
    import os
    import subprocess
    monkeypatch.setattr(mobilecheck, "STOP_GRACE_S", 0.5)
    ready = tmp_path / "ignoring-sigterm"
    code = f"import signal,time,pathlib;signal.signal(signal.SIGTERM, signal.SIG_IGN);pathlib.Path('{ready}').touch();time.sleep(60)"
    proc = subprocess.Popen(f"python3 -c \"{code}\"", shell=True, start_new_session=True)
    until(ready.exists, "the server ignores SIGTERM")
    mobilecheck._stop(proc)

    def group_gone():
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        return False

    until(group_gone, "the process group is gone")


class SleepyClock:
    """The clock boundary of a computer that sleeps: wall time jumps over a night, the monotonic clock counts only
    the awake time. The night is spent inside the first sleep of a wait (the start wait or the stop grace): wall moves
    by the night, the monotonic clock by that sleep only. Wall time starts far from the monotonic one, so a wait that
    mixes the two clocks fails."""

    def __init__(self):
        self.wall, self.mono = 1.7e9, 0.0
        self.night_s = 8 * 3600

    def time(self) -> float:  # what an older version of the wait read: it jumped over every sleep
        return self.wall

    def monotonic(self) -> float:  # what the wait reads now: no sleep is in it
        return self.mono

    def sleep(self, seconds: float) -> None:  # one retry sleep of the wait, with a night inside the first one
        night, self.night_s = self.night_s, 0.0
        self.mono += seconds
        self.wall += seconds + night


def test_the_start_wait_still_has_its_seconds_after_the_computer_slept(monkeypatch):
    """The computer slept in the middle of the wait for the app to come up: after the wake the seconds are still
    there, and an app that answers late is not called dead."""
    clock = SleepyClock()
    monkeypatch.setattr(mobilecheck, "time", clock)
    asked = []

    def urlopen(url, timeout=None):
        asked.append(url)
        if len(asked) < 5:
            raise ConnectionRefusedError("the app is not up yet")
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(mobilecheck.urllib.request, "urlopen", urlopen)
    proc = SimpleNamespace(poll=lambda: None)
    assert mobilecheck._wait_for("http://127.0.0.1:9/", proc, mobilecheck.START_WAIT_S) is True


def test_the_start_wait_gives_up_only_after_its_seconds_of_awake_time(monkeypatch):
    """A night inside the wait does not make it wait for ever either: with no answer the wait ends after the whole
    budget of awake time, not after one retry."""
    clock = SleepyClock()
    monkeypatch.setattr(mobilecheck, "time", clock)

    def refused(url, timeout=None):
        raise ConnectionRefusedError("the app never comes up")

    monkeypatch.setattr(mobilecheck.urllib.request, "urlopen", refused)
    proc = SimpleNamespace(poll=lambda: None)
    assert mobilecheck._wait_for("http://127.0.0.1:9/", proc, mobilecheck.START_WAIT_S) is False
    assert clock.mono >= mobilecheck.START_WAIT_S  # the budget was spent in full: one retry after a night is not it


def test_the_stop_grace_still_has_its_seconds_after_the_computer_slept(monkeypatch, tmp_path):
    """The computer slept in the middle of the grace after the SIGTERM: after the wake the app still has its whole
    grace of awake time to end itself before the SIGKILL."""
    import subprocess
    clock = SleepyClock()
    monkeypatch.setattr(mobilecheck, "time", clock)
    ready = tmp_path / "ignoring-sigterm"
    code = f"import signal,time,pathlib;signal.signal(signal.SIGTERM, signal.SIG_IGN);pathlib.Path('{ready}').touch();time.sleep(60)"
    proc = subprocess.Popen(f"python3 -c \"{code}\"", shell=True, start_new_session=True)
    until(ready.exists, "the server ignores SIGTERM")
    mobilecheck._stop(proc)
    # the grace was spent in full (a night inside it is not awake time), and it ended
    assert mobilecheck.STOP_GRACE_S <= clock.mono < mobilecheck.STOP_GRACE_S + 1


def test_an_app_that_does_not_start_fails_the_merge_check(build_flow, monkeypatch, real_home):
    f = build_flow
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    settings(f, mobile_check={"start_command": "echo no node_modules here; exit 1", "url": "http://127.0.0.1:{port}/"})
    tid = to_review(f, "frontend-dev")
    r = f.post(f"/tasks/{tid}/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK"
    assert "could not start the app" in err["message"] and "no node_modules here" in err["message"]
    assert not f.approvals("merge")


def test_a_runner_failure_keeps_its_own_hint(monkeypatch, tmp_path, real_home):
    from moshpit.sandbox import RunResult
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    monkeypatch.setattr(mobilecheck.sandbox, "run_beside",
                        lambda *a, **kw: RunResult(0, "", limit="output", reason="the output limit"))
    r = mobilecheck.run_project({"start": ["true"], "config": {"url": "http://127.0.0.1:{port}/"},
                                 "viewports": ["phone"]}, tmp_path)
    assert r["status"] == "fail" and r["start_failed"] and "the output limit" in r["message"]
    from moshpit.flow.service import merge_check_message
    msg = merge_check_message({"reason": "mobile_fail", "start_failed": True, "message": r["message"]}, "main")
    assert "could not start the app" in msg and "fix the layout" not in msg.lower()


def test_the_timeout_budget_is_one_overall_timeout_across_viewports(tmp_path, monkeypatch, real_home):
    """The check phase gets one timeout for all viewports together, not one per viewport."""
    from moshpit.sandbox import RunResult
    seen = []

    def fake_run(*a, **kw):
        seen.append(kw["timeout"])
        return RunResult(0, "")

    monkeypatch.setattr(mobilecheck.sandbox, "run_beside", fake_run)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    cfg = {"url": "http://127.0.0.1:{port}/", "paths": ["/"]}
    for vps in (["phone"], ["phone", "tablet", "desktop"]):
        mobilecheck.run_project({"start": ["true"], "config": cfg, "viewports": vps}, tmp_path, timeout=10)
    assert seen == [mobilecheck.START_WAIT_S + 10 + mobilecheck.STOP_GRACE_S + 10] * 2


def test_only_loopback_urls_and_relative_paths(monkeypatch, tmp_path):
    """A path is refused when it is an absolute URL, or when it resolves to another host. A backslash or a control
    character in a path is refused: browsers read those differently (a backslash is a slash, a tab or a newline is
    removed), so " //other.host\\@127.0.0.1/x" reads as loopback in Python but opens another host in a browser.
    Spaces are stripped before the "//" check, so a path that hides an absolute URL behind a space is refused too."""
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    for cfg in ({"url": "http://example.org:{port}/"}, {"url": "http://127.0.0.1:{port}/", "paths": ["http://x.test/"]},
                {"url": "http://127.0.0.1:{port}/", "paths": ["//x.test/"]},
                {"url": "http://127.0.0.1:{port}/", "paths": ["foo:bar"]},
                {"url": "http://127.0.0.1:{port}/", "paths": [" //other.host\\@127.0.0.1/x"]},
                {"url": "http://127.0.0.1:{port}/", "paths": ["\\other.host/x"]},
                {"url": "http://127.0.0.1:{port}/", "paths": ["\t/other.host/x"]},
                {"url": "http://127.0.0.1:{port}/", "paths": ["\n/other.host/x"]},
                {"url": "http://127.0.0.1:{port}/", "paths": [" //x.test/"]},
                {"url": "http://127.0.0.1:{port}/", "paths": [" //x.test@127.0.0.1/x"]}):
        r = mobilecheck.run_project({"start": ["true"], "config": cfg, "viewports": ["phone"]}, tmp_path)
        assert r["status"] == "fail" and "mobile_check" in r["message"]


def test_the_opt_out_decision_must_say_so_in_words(tmp_path, conn):
    repo = tmp_path / "pr"
    (repo / ".moshpit").mkdir(parents=True)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(repo),))
    conn.commit()
    project, data = {"id": "p", "repo_path": str(repo)}, {"mobile": {"required": False, "decision": "D-9"}}

    def decide(q, a):
        (repo / ".moshpit" / "decisions.md").write_text(po.HEAD + f"\n### D-9: {q}\n- Answer: {a}\n- Kind: question\n")
        return mobilecheck.opted_out(conn, project, data)
    assert decide("Cars?", "Yes, automobile parts, desktop only.") is False        # not the word mobile
    assert decide("Mobile first?", "Yes, mobile first.") is False                   # mentions mobile, no opt-out
    assert decide("Mobile support?", "Not required, desktop only.") is True
    assert decide("Mobile?", "We opt-out of mobile.") is True


@pytest.fixture
def slow_moves():
    """url(how, host, wait): a page on 127.0.0.1 that moves on by itself (`how`) to a page on `host` that answers
    after `wait` seconds (None: not before the test ends) and has one small button. `more` adds to the query of that
    page: status=500 is its status; onload=1 makes it add the button only once a late image has loaded. `to` names
    another target."""
    over = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a, **k):
            pass

        def do_GET(self):
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            head, extra, body, status = "", {}, GOOD, 200
            if to := q.get("to"):
                if q["how"] == "meta-refresh":
                    head = f'<meta http-equiv="refresh" content="0; url={to}">'
                elif q["how"] == "script-after-load":
                    head = f"<script>onload = () => location.replace('{to}')</script>"
                else:
                    extra = {"Refresh": f"0; url={to}"}
            else:  # the answer is late on purpose: the check must not look before it is there
                over.wait(None if q.get("wait") == "None" else float(q.get("wait", 0)))
                status = int(q.get("status", 200))
                button = '<a href="#" style="display:inline-block;width:4px;height:4px">.</a>'
                if "onload" in q:  # the image is late on purpose: a look before the load sees no button
                    button = f"<img src='/late?wait=2'><script>onload = () => document.body.innerHTML += `{button}`</script>"
                body = GOOD.replace("<p>Hello there</p>", button)
            raw = body.replace("</head>", head + "</head>").encode()
            with contextlib.suppress(OSError):
                self.send_response(status)
                for key, value in {"Content-Type": "text/html; charset=utf-8", **extra}.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

    servers = [http.server.ThreadingHTTPServer((host, 0), Handler) for host in ("127.0.0.1", "127.0.0.2")]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    at = {host: f"http://{host}:{srv.server_address[1]}" for host, srv in zip(("127.0.0.1", "127.0.0.2"), servers, strict=True)}

    def url(how: str, host: str = "127.0.0.1", wait: float | None = 0, more: str = "", to: str = "") -> str:
        to = to or f"{at[host]}/dest?wait={wait}{more}"
        return f"{at['127.0.0.1']}/start?how={how}&to={quote(to, safe='')}"

    yield url
    over.set()
    for srv in servers:
        srv.shutdown()


MOVES = ["meta-refresh", "refresh-header", "script-after-load"]


@pytest.mark.parametrize("how", MOVES)
def test_a_move_to_another_host_that_answers_late_is_a_redirect_finding(slow_moves, how):
    if not find_chrome():
        pytest.skip("no browser")
    res = mobilecheck.check_pages([slow_moves(how, "127.0.0.2", 7)], "phone")
    assert [f["kind"] for f in res["findings"]] == ["offsite-redirect"] and "127.0.0.2" in res["findings"][0]["detail"], res


@pytest.mark.parametrize("how", MOVES)
def test_a_page_that_moves_on_to_a_late_page_is_checked_there(slow_moves, how):
    if not find_chrome():
        pytest.skip("no browser")
    res = mobilecheck.check_pages([slow_moves(how, "127.0.0.1", 7)], "phone")
    assert kinds(res) == {"small-touch-target"}, res


@pytest.mark.parametrize("host, kind", [("127.0.0.2", "offsite-redirect"), ("127.0.0.1", "page-load-failed")])
def test_a_move_that_never_lands_is_a_finding(slow_moves, monkeypatch, host, kind):
    if not find_chrome():
        pytest.skip("no browser")
    monkeypatch.setattr(mobilecheck, "MOVE_WAIT_MS", 2000)
    res = mobilecheck.check_pages([slow_moves("meta-refresh", host, None)], "phone")
    assert [f["kind"] for f in res["findings"]] == [kind], res
    if kind == "page-load-failed":
        assert "keeps moving on or does not answer" in res["findings"][0]["detail"], res


def test_a_redirect_to_another_host_that_fails_at_once_is_a_redirect_finding(redirect_sites):
    if not find_chrome():
        pytest.skip("no browser")
    first, _ = redirect_sites
    res = mobilecheck.check_pages([f"{first}/go/{quote('http://127.0.0.2:1/', safe='')}"], "phone")
    assert [f["kind"] for f in res["findings"]] == ["offsite-redirect"] and "127.0.0.2:1" in res["findings"][0]["detail"], res


@pytest.mark.parametrize("to", ["mailto:a@b.example", "tel:123", "myapp://open"])
def test_a_link_to_an_app_that_the_page_opens_is_no_redirect(slow_moves, to):
    if not find_chrome():
        pytest.skip("no browser")
    assert mobilecheck.check_pages([slow_moves("script-after-load", to=to)], "phone")["findings"] == []


@pytest.mark.parametrize("wait", [0, 7])
def test_the_status_of_the_page_it_moved_on_to_counts(slow_moves, wait):
    if not find_chrome():
        pytest.skip("no browser")
    res = mobilecheck.check_pages([slow_moves("script-after-load", wait=wait, more="&status=500")], "phone")
    assert [f["kind"] for f in res["findings"]] == ["page-load-failed"] and "HTTP 500" in res["findings"][0]["detail"], res


def test_the_page_it_moved_on_to_is_looked_at_once_it_has_loaded(slow_moves):
    if not find_chrome():
        pytest.skip("no browser")
    res = mobilecheck.check_pages([slow_moves("meta-refresh", wait=7, more="&onload=1")], "phone")
    assert kinds(res) == {"small-touch-target"}, res


# The app of a check in its sandbox. "The other host" is 127.0.0.2 in the same private network.
MOVING_APP = """
import http.server, sys, threading, time
SMALL = '<a href="#" style="display:inline-block;width:4px;height:4px">.</a>'
HEAD = '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">'
other = http.server.ThreadingHTTPServer(("127.0.0.2", 0), None)

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path, extra, body, status = self.path, {}, "<p>hi</p>", 200
        away = f"http://127.0.0.2:{other.server_port}/late"
        if path == "/meta-away": body = f'<meta http-equiv="refresh" content="0; url={away}">'
        if path == "/header-away": extra = {"Refresh": f"0; url={away}"}
        if path == "/script-away": body = f"<script>onload = () => location.replace('{away}')</script>"
        if path == "/meta-local": body = '<meta http-equiv="refresh" content="0; url=/small-late">'
        if path == "/meta-500": body = '<meta http-equiv="refresh" content="0; url=/500">'
        if path == "/meta-never": body = '<meta http-equiv="refresh" content="0; url=/never">'
        if path == "/mail": body = "<script>onload = () => location.href = 'mailto:a@b.example'</script><p>hi</p>"
        if path == "/never": time.sleep(600)
        if path in ("/late", "/small-late"): time.sleep(7)  # later than the check's idle wait
        if path.startswith("/small"): body = SMALL
        if path == "/500": status = 500
        raw = (HEAD + body).encode()
        self.send_response(status)
        for key, value in {"Content-Type": "text/html", "Content-Length": str(len(raw)), **extra}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

other.RequestHandlerClass = H
threading.Thread(target=other.serve_forever, daemon=True).start()
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


def _moving_check(tmp_path, paths, viewports, timeout):
    if not find_chrome():
        pytest.skip("no browser")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "app.py").write_text(MOVING_APP)
    spec = {"start": ["python3", "app.py", "{port}"], "viewports": viewports,
            "config": {"url": "http://127.0.0.1:{port}/", "paths": paths}}
    return mobilecheck.run_project(spec, wt, timeout=timeout)


def test_pages_that_move_on_are_judged_the_same_in_the_sandbox(tmp_path, real_home):
    paths = ["/meta-away", "/header-away", "/script-away", "/meta-local", "/meta-500", "/mail", "/meta-never"]
    r = _moving_check(tmp_path, paths, ["phone"], 200)
    found = {(f["url"].rsplit("/", 1)[1], f["kind"]) for f in r["findings"]}
    assert r["status"] == "fail" and "timed out" not in r["message"], r
    assert found == {("meta-away", "offsite-redirect"), ("header-away", "offsite-redirect"),
                     ("script-away", "offsite-redirect"), ("meta-local", "small-touch-target"),
                     ("meta-500", "page-load-failed"), ("meta-never", "page-load-failed")}, r


def test_a_check_out_of_time_names_what_it_finished_and_does_not_pass(tmp_path, real_home):
    r = _moving_check(tmp_path, ["/small", "/meta-never"], ["phone", "desktop"], 20)  # the move wait alone is 30 s
    assert r["status"] == "fail" and r["message"] == "the mobile check timed out after 20s; 1 of 4 page checks finished", r
    assert [(f["url"].rsplit("/", 1)[1], f["kind"], f["viewport"]) for f in r["findings"]] == [
        ("small", "small-touch-target", "phone")], r


def test_a_check_out_of_time_after_clean_pages_does_not_pass(tmp_path, real_home):
    r = _moving_check(tmp_path, ["/", "/meta-never"], ["phone"], 20)
    assert r["status"] == "fail" and "1 of 2 page checks finished" in r["message"] and r["findings"] == [], r


def test_the_task_message_of_a_check_out_of_time_says_so_with_findings():
    from moshpit.flow import service
    f = {"url": "u", "kind": "k", "where": "w", "detail": "d", "viewport": "phone"}
    m = {"reason": "mobile_fail", "message": "the mobile check timed out after 20s; 1 of 4 page checks finished", "findings": [f]}
    text = service.merge_check_message(m, "main")
    assert "1 of 4 page checks finished" in text and "u k w: d" in text


def test_a_long_element_name_is_cut_and_the_findings_are_kept(tmp_path, real_home, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "MOVING_APP", MOVING_APP.replace("SMALL = '<a ", "SMALL = '<a id=\"' + 'A' * 70000 + '\" "))
    r = _moving_check(tmp_path, ["/small"], ["phone"], 60)
    assert {f["kind"] for f in r["findings"]} == {"small-touch-target"}, r["message"]
    assert all(len(f["where"]) <= 300 for f in r["findings"])


def test_each_finding_of_a_check_out_of_time_is_named_once(tmp_path, real_home):
    r = _moving_check(tmp_path, ["/small", "/small2", "/meta-never"], ["phone"], 25)
    assert "2 of 3 page checks" in r["message"], r
    assert [f["url"].rsplit("/", 1)[1] for f in r["findings"]] == ["small", "small2"], r


def test_a_page_with_very_many_long_findings_is_still_reported_when_time_runs_out(tmp_path, real_home, monkeypatch):
    """Many script errors of non-ASCII text: its report is far longer than a pipe holds."""
    errors = "SMALL = \"<script>for (let i = 0; i < 150; i++) setTimeout(() => { throw new Error('a\\\\n' + '\\\\u00e9'.repeat(200)) })</script>\" + "
    monkeypatch.setattr(sys.modules[__name__], "MOVING_APP", MOVING_APP.replace("SMALL = ", errors))
    r = _moving_check(tmp_path, ["/small", "/meta-never"], ["phone"], 25)
    assert "1 of 2 page checks" in r["message"], r["message"]
    assert len(r["findings"]) == mobilecheck.MAX_FINDINGS_PER_PAGE
    assert all(len(f["detail"]) <= 300 and "\n" not in f["detail"] for f in r["findings"])
