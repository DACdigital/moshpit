"""The project home pushes nothing sideways: no horizontal scroll at the widths a window is often set to.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("home")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    with serve(create_app(path, ui_dist=DIST)) as base:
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


# What sticks out past the window's right edge, for the failure message: visible elements past the edge that no
# ancestor clips. Fixed things and hidden things are left out: they are not what makes the page scroll.
WIDE = """() => {
    const cw = document.documentElement.clientWidth
    const clipped = (el) => {
        for (let p = el.parentElement; p; p = p.parentElement) if (getComputedStyle(p).overflowX !== 'visible') return true
        return false
    }
    const name = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
        (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/).join('.') : '')
    const out = []
    for (const el of document.querySelectorAll('body *')) {
        const r = el.getBoundingClientRect()
        const cs = getComputedStyle(el)
        if (r.right > cw + 0.5 && r.width > 0 && r.height > 0 && cs.position !== 'fixed' && cs.visibility !== 'hidden' && !clipped(el))
            out.push(`${name(el)} right=${Math.round(r.right)} width=${Math.round(r.width)}`)
    }
    return out.slice(0, 10)
}"""


@pytest.mark.parametrize("width", [390, 901, 1280])
def test_the_project_home_pushes_nothing_sideways(browser, base_url, width):
    ctx = browser.new_context(viewport={"width": width, "height": 900})
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.wait_for_function("document.fonts.status === 'loaded'")
        page.locator(".page-h h1").wait_for()  # the project's detail has arrived
        page.locator("h2:has-text('The crew')").wait_for()  # the cards below have loaded too
        said = page.evaluate("document.documentElement.scrollWidth")
        wide = page.evaluate(WIDE) if said > width else []
        assert said <= width, f"the page is {said}px wide in a {width}px window, pushed sideways by: {wide}"
    finally:
        ctx.close()


def test_the_hovered_legend_card_stays_inside_the_window(browser, base_url):
    """The card under the pointer shows, and the rightmost leg's card stays inside the window.

    Anchored to its leg's left edge the rightmost card pushed the page sideways (917px in a 901px window);
    anchored to the leg's right edge it cannot leave the window, and the fade stays as it was."""
    ctx = browser.new_context(viewport={"width": 901, "height": 900})
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.wait_for_function("document.fonts.status === 'loaded'")
        page.locator(".page-h h1").wait_for()  # the project's detail has arrived
        legs = page.locator(".leg").filter(has=page.locator(".hc"))
        legs.first.wait_for()

        def x_of(n):
            box = legs.nth(n).bounding_box()
            return box["x"] if box else -1

        leg = legs.nth(max(range(legs.count()), key=x_of))  # the rightmost leg with a card
        leg.hover()
        card = leg.locator(".hc")
        # the fade runs: wait for the shown state within a bound, not a fixed sleep
        page.wait_for_function(
            "(el) => getComputedStyle(el).opacity === '1'", arg=card.element_handle(), timeout=5000
        )
        box = card.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 901, \
            f"the hovered card leaves the window: {box}"
    finally:
        ctx.close()