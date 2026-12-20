"""Phone and tablet checks for the UI: no sideways page scroll, big touch targets, a usable menu.

Skipped when playwright, a browser or ui/dist is missing."""

import shutil
import socket
import threading
from itertools import pairwise
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
TABLET = {"width": 820, "height": 1180}
PAGES = ["", "/new", f"/p/{DEMO_ID}", f"/p/{DEMO_ID}/approvals", f"/p/{DEMO_ID}/inbox", f"/p/{DEMO_ID}/discovery",
         f"/p/{DEMO_ID}/design", f"/p/{DEMO_ID}/crew", f"/p/{DEMO_ID}/compare", f"/p/{DEMO_ID}/runs",
         f"/p/{DEMO_ID}/gates", f"/p/{DEMO_ID}/audit", f"/p/{DEMO_ID}/outcomes", f"/p/{DEMO_ID}/roadmap"]


class BaseUrl(str):
    """The server's URL, and the app behind it: a page logs in with the one-time URL the way a person does."""
    app = None

    def login(self, page) -> None:
        page.goto(self.app.state.session.new_login_url(str(self)))


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("mobile")
    seed_demo(tmp / "m.db", tmp / "repo")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(tmp / "m.db", ui_dist=DIST)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    url = BaseUrl(f"http://127.0.0.1:{port}")
    url.app = app
    yield url
    server.should_exit = True
    t.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def open_page(browser, base_url, path, viewport):
    ctx = browser.new_context(viewport=viewport, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    base_url.login(page)
    page.goto(f"{base_url}/#{path}")
    page.wait_for_selector("main.content *")
    page.wait_for_timeout(400)
    return ctx, page


@pytest.mark.parametrize("viewport", [PHONE, TABLET], ids=["phone", "tablet"])
@pytest.mark.parametrize("path", PAGES)
def test_no_sideways_scroll(browser, base_url, path, viewport):
    ctx, page = open_page(browser, base_url, path, viewport)
    try:
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert w[0] <= w[1], f"{path or '/'} scrolls sideways: {w[0]} > {w[1]}"
    finally:
        ctx.close()


def test_approval_buttons_are_big_enough(browser, base_url):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/approvals", PHONE)
    try:
        boxes = [page.get_by_role("button", name=n).nth(i).bounding_box() for n in ("Approve", "Reject") for i in range(3)]
        assert len(boxes) == 6
        for b in boxes:
            assert b["height"] >= 44 and b["width"] >= 44
    finally:
        ctx.close()


def test_touch_targets_on_main_pages(browser, base_url):
    for path in (f"/p/{DEMO_ID}", f"/p/{DEMO_ID}/approvals", f"/p/{DEMO_ID}/gates"):
        ctx, page = open_page(browser, base_url, path, PHONE)
        try:
            small = page.evaluate("""() => [...document.querySelectorAll('main button, header button, nav button, nav a, select')]
              .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && (r.height < 44 || r.width < 44) })
              .map(e => e.tagName + ' ' + (e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 20))""")
            assert small == [], f"{path}: small touch targets {small}"
        finally:
            ctx.close()


def test_menu_and_bottom_bar_work_on_phone(browser, base_url):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}", PHONE)
    try:
        bar = page.get_by_role("navigation", name="Quick links")
        assert bar.is_visible()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'hidden'")  # drawer is closed
        page.get_by_role("button", name="Menu").click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'visible'")
        page.wait_for_timeout(250)  # the slide-in
        audit = page.get_by_role("link", name="Audit")
        assert 0 <= audit.bounding_box()["x"] < 390
        audit.click()
        page.wait_for_url("**/audit")
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'hidden'")  # drawer closed again
        bar.get_by_role("link", name="Passes").click()
        page.wait_for_url("**/approvals")
        # closed drawer links are out of the tab order; Escape closes it and focus goes back to the button
        assert page.evaluate("getComputedStyle(document.getElementById('side')).visibility") == "hidden"
        menu = page.get_by_role("button", name="Menu")
        menu.click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'visible'")
        assert menu.get_attribute("aria-expanded") == "true"
        assert page.evaluate("document.getElementById('side').contains(document.activeElement)")
        page.keyboard.press("Escape")
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'hidden'")
        assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Menu"
        # tapping the link of the page you are on also closes it
        menu.click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'visible'")
        page.locator("#side").get_by_role("link", name="Approvals").first.click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'hidden'")
    finally:
        ctx.close()


def test_desktop_keeps_the_sidebar(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        page.wait_for_selector("main.content *")
        assert page.get_by_role("link", name="Audit").first.bounding_box()["x"] >= 0
        assert not page.get_by_role("navigation", name="Quick links").is_visible()
        assert not page.get_by_role("button", name="Menu").is_visible()
    finally:
        ctx.close()


@pytest.fixture(scope="module")
def long_path_url(tmp_path_factory):
    """A server whose demo project sits in a folder with a very long name, whatever the temp dir is."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("mobile-long")
    seed_demo(tmp / "m.db", tmp / ("longfolder" * 12) / "repo")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(tmp / "m.db", ui_dist=DIST)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    url = BaseUrl(f"http://127.0.0.1:{port}")
    url.app = app
    yield url
    server.should_exit = True
    t.join(timeout=5)


def test_long_project_path_does_not_widen_the_phone_page(browser, long_path_url):
    ctx, page = open_page(browser, long_path_url, f"/p/{DEMO_ID}", PHONE)
    try:
        assert page.evaluate("document.querySelector('.page-h .sub').textContent.length") > 100  # the path is on screen
        assert page.evaluate("innerWidth") == PHONE["width"], "a long path made the phone page wider than the screen"
        page.get_by_role("button", name="Menu").click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'visible'")
        page.wait_for_function("getComputedStyle(document.getElementById('side')).transform === 'none'",
                               timeout=5000)  # the slide-in is done
        links = page.locator("#side nav a")
        boxes = [links.nth(i).bounding_box() for i in range(links.count())]
        assert len(boxes) >= 10
        for a, b in pairwise(boxes):
            assert a["y"] + a["height"] <= b["y"] + 0.5, "two menu links overlap"
        links.last.click()
        page.wait_for_url("**/audit")
    finally:
        ctx.close()
