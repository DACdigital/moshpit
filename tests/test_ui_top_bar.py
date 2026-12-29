"""The top bar on a laptop and a desktop: the project's name and every chip show their whole text.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

# the name and the chips whose own text reaches past their box
CUT = """() => [...document.querySelectorAll('.top > .ttl, .top .chip')].filter((box) =>
    [...box.childNodes].filter((n) => n.nodeType === 3).some((n) => {
        const text = document.createRange()
        text.selectNodeContents(n)
        return text.getBoundingClientRect().right > box.getBoundingClientRect().right + 0.5
    })).map((box) => box.textContent)"""


@pytest.mark.parametrize("width", [901, 1041, 1280, 1440, 1601, 1920])
def test_the_top_bar_cuts_no_text(browser, served, width):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport={"width": width, "height": 800})
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.locator(".top .chip", has_text="running").wait_for()
        page.locator(".top .chip", has_text="Seats").wait_for()
        page.wait_for_function("document.fonts.status === 'loaded'")
        assert page.evaluate(CUT) == []
    finally:
        close_page(page)


def _open_demo(browser, url, size, sandbox, where=""):
    page = browser.new_page(viewport={"width": size[0], "height": size[1]})
    if sandbox == "warns":
        page.route("**/v1/overview", _warned)
    page.goto(f"{url}/#/p/{DEMO_ID}{where}")
    page.locator(".top .chip:has-text('Seats'), .strip-words span").first.wait_for()  # the project has arrived
    page.locator(".sandbox-warn").wait_for(state="visible" if sandbox == "warns" else "detached")
    page.wait_for_function("document.fonts.status === 'loaded'")
    return page


def test_the_warning_moves_no_stop_button_on_a_phone(browser, served):  # noqa: F811
    boxes = {}
    for sandbox in ("works", "warns"):
        page = _open_demo(browser, served[0], (390, 844), sandbox)
        try:
            boxes[sandbox] = page.locator(".phone-strip .strip-stop").bounding_box()
            if sandbox == "warns":
                warning = page.locator(".sandbox-warn").bounding_box()
                assert warning["y"] + warning["height"] <= page.locator(".tabbar").bounding_box()["y"]
        finally:
            close_page(page)
    assert boxes["works"] == boxes["warns"]


@pytest.mark.parametrize("sandbox", ["works", "warns"])
@pytest.mark.parametrize("width", [1041, 1280])
def test_the_chat_box_for_writing_is_on_the_screen_under_a_bar_of_rows(browser, served, width, sandbox):  # noqa: F811
    page = _open_demo(browser, served[0], (width, 768), sandbox, "/discovery")
    try:
        send = page.get_by_role("button", name="Send", exact=True)
        page.wait_for_function("""() => { const b = [...document.querySelectorAll('.chat button')]
            .find(e => e.textContent.trim() === 'Send'); return b && b.getBoundingClientRect().bottom <= innerHeight }""")
        box = send.bounding_box()
        assert box["y"] + box["height"] <= 768
    finally:
        close_page(page)


def _warned(route):
    warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
    route.fulfill(json=route.fetch().json() | {"sandbox": warning})


@pytest.mark.parametrize("sandbox", ["works", "warns"])
@pytest.mark.parametrize("width", [901, 1041, 1280, 1440, 1920])
def test_the_emergency_stop_stands_at_the_right_edge_beside_the_meter(browser, served, width, sandbox):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport={"width": width, "height": 800})
    try:
        if sandbox == "warns":
            page.route("**/v1/overview", _warned)
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.locator(".top .chip", has_text="Seats").wait_for()
        page.locator(".sandbox-warn").wait_for(state="visible" if sandbox == "warns" else "detached")
        page.wait_for_function("document.fonts.status === 'loaded'")
        bar, meter, kill, theme = (page.locator(f".top{part}").bounding_box()
                                   for part in ("", " .meter", " .btn-kill", " .seg2"))
        assert bar["x"] + bar["width"] - (theme["x"] + theme["width"]) == pytest.approx(24, abs=1)
        assert 0 <= kill["x"] - (meter["x"] + meter["width"]) <= 16 and theme["x"] > kill["x"]
        assert abs((kill["y"] + kill["height"] / 2) - (meter["y"] + meter["height"] / 2)) < 2
    finally:
        close_page(page)
