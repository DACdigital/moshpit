"""The Discovery page while the overview and the fonts are still on the way: a button shows only where it stays, and
what a person writes then stays, on a phone, a tablet and a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.test_ui_card_buttons import HOLD_FONT_LIMIT, SIZES
from tests.test_ui_first_load import Detail, _box, _drawn, _place, _send, app  # noqa: F401
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

OVERVIEW = "**/v1/overview"
FONTS = "**/*.ttf"


def _tall(route):
    """The overview with the warning that makes the top bar, on a phone the page, taller."""
    warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
    route.fulfill(json=route.fetch().json() | {"sandbox": warning})


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("last", ["overview", "fonts"])
def test_send_stays_where_it_first_shows(browser, app, last, size):  # noqa: F811
    held, fonts = Detail(), Detail()
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route(OVERVIEW, held)
        page.route(FONTS, fonts)
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery", wait_until="domcontentloaded")
        page.locator(".top .chip:has-text('Seats'), .strip-words span").wait_for()  # the project is in; on a phone: the strip
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None and held and fonts
        release = {"overview": lambda: held.let_in(_tall), "fonts": lambda: fonts.let_in()}
        first, final = sorted(release, key=lambda n: n == last)
        release[first]()
        if first == "overview":  # in before the look: an answer still on its way would pass it for the wrong reason
            page.locator(".sandbox-warn").wait_for()
        else:
            page.wait_for_function("document.fonts.status === 'loaded'")
        _drawn(page)
        assert _place(page) is None
        release[final]()
        _send(page).wait_for()
        _box(page).fill("written while the page loads")
        seen = _place(page)
        page.locator(".sandbox-warn").wait_for()
        page.wait_for_function("document.fonts.status === 'loaded'")
        _drawn(page)
        assert _place(page) == seen and _box(page).input_value() == "written while the page loads"
    finally:
        close_page(page)


WAITS = """window.waited = false
new MutationObserver(() => { window.waited ||= document.body.innerText.includes('Loading the project') })
    .observe(document.body, {subtree: true, childList: true, characterData: true})"""


def _go(page, where):
    page.evaluate(f"location.hash = '#/{where}'")


def test_a_page_change_does_not_wait_once_the_fonts_are_in(browser, app):  # noqa: F811
    page = browser.new_page(viewport=SIZES["laptop"])
    try:
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery")
        _send(page).wait_for()
        page.evaluate(WAITS)
        for where, name in (("runs", "Runs"), ("approvals", "Approvals"), ("discovery", "Discovery")):
            _go(page, f"p/{DEMO_ID}/{where}")
            page.get_by_role("heading", name=name).first.wait_for()
        assert not page.evaluate("window.waited")
    finally:
        close_page(page)


def test_a_font_that_never_comes_is_waited_for_once(browser, app):  # noqa: F811
    fonts = Detail()
    page = browser.new_page(viewport=SIZES["laptop"])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route(FONTS, fonts)
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery", wait_until="domcontentloaded")
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
        page.evaluate("window.fontLimit.splice(0).forEach(run => run())")
        _send(page).wait_for()
        # from here no limit runs any more: whatever waited for the fonts again would never show
        _go(page, f"p/{DEMO_ID}/approvals")
        page.locator("article.pass").first.wait_for()
        _go(page, "new")
        page.get_by_role("heading", name="New project").first.wait_for()
        _go(page, f"p/{DEMO_ID}/discovery")
        _send(page).wait_for()
        assert fonts, "the fonts were not held"
    finally:
        fonts.let_in(lambda route: route.abort())
        close_page(page)
