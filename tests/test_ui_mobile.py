"""Phone and tablet checks for the UI: no sideways page scroll, big touch targets, a usable menu.

Skipped when playwright, a browser or ui/dist is missing."""

import contextlib
import shutil
from itertools import pairwise
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve
from tests.waiting import WAIT_S

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
TABLET = {"width": 820, "height": 1180}
PAGES = ["", "/new", f"/p/{DEMO_ID}", f"/p/{DEMO_ID}/approvals", f"/p/{DEMO_ID}/inbox", f"/p/{DEMO_ID}/discovery",
         f"/p/{DEMO_ID}/design", f"/p/{DEMO_ID}/crew", f"/p/{DEMO_ID}/compare", f"/p/{DEMO_ID}/time", f"/p/{DEMO_ID}/runs",
         f"/p/{DEMO_ID}/gates", f"/p/{DEMO_ID}/audit", f"/p/{DEMO_ID}/outcomes", f"/p/{DEMO_ID}/roadmap",
         "/notes", f"/p/{DEMO_ID}/notes", f"/p/{DEMO_ID}/reviews"]


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("mobile")
    seed_demo(tmp / "m.db", tmp / "repo")
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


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
    try:
        page = ctx.new_page()
        page.goto(f"{base_url}/#{path}")
        page.wait_for_selector("main.content *")
        page.wait_for_function("!document.querySelector('main.content .spin')")
        page.locator(".side .ver").wait_for(state="attached")  # the sidebar's data too: it can come after the page's
        page.wait_for_function("document.fonts.status === 'loaded'")  # the fonts are in, so the measured layout is final
    except BaseException:  # a page left open keeps its connection to the server, and a server that cannot stop
        # fails whoever owns it: close the context, then let the original error (a slow goto, a failed wait) through
        with contextlib.suppress(Exception):
            ctx.close()
        raise
    return ctx, page


@pytest.mark.parametrize("viewport", [PHONE, TABLET], ids=["phone", "tablet"])
@pytest.mark.parametrize("path", PAGES)
def test_no_sideways_scroll(browser, base_url, path, viewport):
    ctx, page = open_page(browser, base_url, path, viewport)
    try:
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        # a phone widens its layout viewport to fit wide content, so innerWidth is no limit
        assert w[0] <= viewport["width"] and w[1] == viewport["width"], f"{path or '/'} scrolls sideways: {w}"
    finally:
        ctx.close()


SEAM_BOX = """() => {
    const top = document.querySelector('header.top')
    const st = getComputedStyle(top, '::after')
    if (st.display === 'none' || st.content === 'none') return { drawn: false }
    let cb = null
    for (let e = top; e && !cb; e = e.parentElement) {
        const p = getComputedStyle(e)
        if (p.position !== 'static') {
            const b = e.getBoundingClientRect()
            cb = { bottom: b.bottom - parseFloat(p.borderBottomWidth) }
        }
    }
    if (!cb) cb = { bottom: innerHeight - scrollY }
    const bottom = cb.bottom - parseFloat(st.bottom)
    return { drawn: true, top: bottom - parseFloat(st.borderBottomWidth), bottom,
             head: [top.getBoundingClientRect().top, top.getBoundingClientRect().bottom] }
}"""


@pytest.mark.parametrize("viewport", [PHONE, TABLET], ids=["phone", "tablet"])
def test_seam_stays_with_the_header(browser, base_url, viewport):
    """The header's dashed stitch is absolutely positioned; a static .top makes it resolve against the
    initial containing block and draw mid-page when scrolled. It must stay inside the header."""
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}", viewport)
    try:
        seam = page.evaluate(SEAM_BOX)
        assert seam["drawn"], "the header seam is not drawn"
        head_top, head_bottom = seam["head"]
        assert seam["top"] >= head_top - 1 and seam["bottom"] <= head_bottom + 1, (
            f"the seam draws outside the header: seam {seam['top']:.0f}..{seam['bottom']:.0f}px, "
            f"header {head_top:.0f}..{head_bottom:.0f}px")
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
        page.wait_for_function("getComputedStyle(document.getElementById('side')).transform === 'none'")  # the slide-in is done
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
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("mobile-long")
    seed_demo(tmp / "m.db", tmp / ("longfolder" * 12) / "repo")
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


def test_long_project_path_does_not_widen_the_phone_page(browser, long_path_url):
    ctx, page = open_page(browser, long_path_url, f"/p/{DEMO_ID}", PHONE)
    try:
        page.wait_for_selector(".page-h .sub")  # the path row shows up only when the project detail has loaded
        assert page.evaluate("document.querySelector('.page-h .sub').textContent.length") > 100  # the path is on screen
        assert page.evaluate("innerWidth") == PHONE["width"], "a long path made the phone page wider than the screen"
        page.get_by_role("button", name="Menu").click()
        page.wait_for_function("getComputedStyle(document.getElementById('side')).visibility === 'visible'")
        page.wait_for_function("getComputedStyle(document.getElementById('side')).transform === 'none'",
                               timeout=WAIT_S * 1000)  # the slide-in is done; the usual wait (tests/waiting.py)
        links = page.locator("#side nav a")
        boxes = [links.nth(i).bounding_box() for i in range(links.count())]
        assert len(boxes) >= 10
        for a, b in pairwise(boxes):
            assert a["y"] + a["height"] <= b["y"] + 0.5, "two menu links overlap"
        links.last.click()
        page.wait_for_url("**/phones")
    finally:
        ctx.close()
