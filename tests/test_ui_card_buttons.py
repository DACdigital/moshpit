"""The buttons of a card on the Approvals screen stay where they first show, on a phone, a tablet, a narrow laptop window and a desktop.
Answers that can arrive after the list of approvals make the area above the card taller: the project and the overview
(a sandbox warning), which the screen waits for, and the usage meter, which it does not wait for. The web fonts change
the height of the text: the screen waits for them too, for a limited time.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

LATE = {"project": re.compile(rf"/v1/projects/{DEMO_ID}$"), "overview": re.compile(r"/v1/overview$"),
        "meter": re.compile(r"/v1/usage/meter$")}
DRAWN = {"project": "header.top .mode-chip, .strip-words span","overview": ".sandbox-warn"}
SIZES = {"phone": {"width": 390, "height": 844}, "tablet": {"width": 768, "height": 1024},
         "laptop": {"width": 1041, "height": 800}, "desktop": {"width": 1280, "height": 800}}
NORMAL = {"seat": "default", "five_hour": 0.91, "seven_day": 0.4, "age_s": 30}
READINGS = {"normal": NORMAL, "stale": NORMAL | {"stale": True, "age_s": 4000, "poll_error": "no answer"},
            "missing": None}
BUTTONS = ("Approve", "Ask for changes", "Withdraw")  # a merge card: a rejection goes back to the builder
TITLE_FONT = "**/Barlow-Bold.ttf"  # the font of the card's title
DISPLAY_FONT = "**/MetalMania-Regular.ttf"  # the font of the headings
# The page's own limit on the wait for a font runs when the test says so, not by the clock.
HOLD_FONT_LIMIT = """
    const later = window.setTimeout.bind(window)
    window.fontLimit = []
    window.setTimeout = (run, ms, ...args) => ms === 3000 ? window.fontLimit.push(run) : later(run, ms, ...args)
"""


def _answer(name, route):
    """The server's answer; the overview with the warning that makes the header taller."""
    if name == "overview":
        warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
        route.fulfill(json=route.fetch().json() | {"sandbox": warning})
    else:
        route.continue_()


def _open_holding(page, url, names):
    """Open the Approvals screen with these answers held back, and wait until the list of approvals is in."""
    held = {name: [] for name in names}
    for name in names:
        page.route(LATE[name], held[name].append)
    with page.expect_response("**/approvals*") as listed:
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
    listed.value.finished()
    return held


def _release(page, held, name):
    assert held[name], f"the page did not ask for the {name}"
    for route in held[name]:
        _answer(name, route)
    page.unroute(LATE[name])  # a later request goes to the server
    page.locator(DRAWN[name]).wait_for()


def _places(page):
    """Where each button of the merge card is now; a button that is not there has no place."""
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")  # it is drawn
    card = page.locator("article.pass", has_text="Merge task T-2")
    found = {name: card.get_by_role("button", name=name) for name in BUTTONS}
    return {name: button.bounding_box() for name, button in found.items() if button.count()}


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("last", DRAWN)
def test_the_buttons_do_not_move_when_late_data_arrives(browser, served, last, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held = _open_holding(page, url, DRAWN)
        seen = [_places(page)]
        for name in sorted(DRAWN, key=lambda n: n == last):
            _release(page, held, name)
            seen.append(_places(page))
        assert list(seen[-1]) == list(BUTTONS)
        assert [places for places in seen if places and places != seen[-1]] == []
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("reading", READINGS)
def test_the_buttons_do_not_wait_for_the_meter_or_move_when_it_answers(browser, served, tmp_path, reading, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held = _open_holding(page, url, LATE)
        for name in DRAWN:
            _release(page, held, name)
        approve = page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve")
        approve.wait_for()  # the meter is still held
        before = _places(page)
        with page.expect_response("**/usage/meter") as answer:
            for route in held["meter"]:
                seat = READINGS[reading]
                route.fulfill(json={"seats": [seat]}) if seat else route.fulfill(status=500, body="no")
        answer.value.finished()
        if reading != "missing" and SIZES[size]["width"] > 900:  # a phone has the reading in its panel, not the page
            page.locator(".meter .age").wait_for()
        assert _places(page) == before
        approve.scroll_into_view_if_needed()
        page.screenshot(path=tmp_path / f"card-buttons-{reading}-{size}.png")
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("hung", DRAWN)
def test_a_person_can_see_the_approvals_when_an_answer_never_comes(browser, served, tmp_path, hung, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held = _open_holding(page, url, [hung])
        way_out = page.get_by_role("button", name="Show approvals now")
        way_out.wait_for()
        assert _places(page) == {} and way_out.bounding_box()["height"] >= (44 if size == "phone" else 1)
        page.screenshot(path=tmp_path / f"card-waiting-{hung}-{size}.png")
        way_out.click()
        page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve").wait_for()
        assert way_out.count() == 0 and held[hung]
    finally:
        close_page(page)


def wide_fallback(route):
    """The app's stylesheet with a much wider font than Barlow as the fallback, the same on every computer."""
    css = route.fetch().text()
    assert "system-ui" in css
    route.fulfill(body=css.replace("system-ui", "'Metal Mania'"), content_type="text/css")


def _open_with_font(browser, url, pattern, on_font):
    """The Approvals screen on a phone with every other answer in; `on_font(route)` handles the font at `pattern`."""
    page = browser.new_page(viewport=SIZES["phone"])
    page.add_init_script(HOLD_FONT_LIMIT)
    page.route("**/assets/*.css", wide_fallback)
    page.route(pattern, on_font)
    held = _open_holding(page, url, DRAWN)
    for name in DRAWN:
        _release(page, held, name)
    return page


def _approve(page):
    return page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve")


def test_the_buttons_do_not_move_when_the_title_font_arrives_late(browser, served):  # noqa: F811
    url, _ = served
    font = []
    page = _open_with_font(browser, url, TITLE_FONT, font.append)
    try:
        seen = [_places(page)]
        assert font, "the page did not ask for the font of the title"
        for route in font:
            route.continue_()
        _approve(page).wait_for()
        page.wait_for_function("document.fonts.status === 'loaded'")
        seen.append(_places(page))
        assert list(seen[-1]) == list(BUTTONS)
        assert [places for places in seen if places and places != seen[-1]] == []
    finally:
        close_page(page)


def test_the_buttons_do_not_wait_for_a_font_the_card_does_not_use(browser, served):  # noqa: F811
    url, _ = served
    unused = []
    page = _open_with_font(browser, url, "**/Barlow-SemiBold.ttf", unused.append)
    try:
        _approve(page).wait_for()  # the limit is held back: a wait for this font would never end
    finally:
        close_page(page)


def test_the_buttons_show_when_the_title_font_fails(browser, served):  # noqa: F811
    url, _ = served
    page = _open_with_font(browser, url, TITLE_FONT, lambda route: route.abort())
    try:
        _approve(page).wait_for()  # the limit is held back: only the failure lets the cards in
        assert list(_places(page)) == list(BUTTONS)
    finally:
        close_page(page)


@pytest.mark.parametrize("way", ["limit", "button"])
@pytest.mark.parametrize("face", [TITLE_FONT, DISPLAY_FONT], ids=["title", "heading"])
def test_a_font_that_never_answers_does_not_hide_the_buttons(browser, served, face, way):  # noqa: F811
    url, _ = served
    font = []
    page = _open_with_font(browser, url, face, font.append)
    try:
        way_out = page.get_by_role("button", name="Show approvals now")
        way_out.wait_for()
        assert _places(page) == {}
        if way == "limit":
            page.evaluate("window.fontLimit.forEach(run => run())")
        else:
            way_out.click()
        _approve(page).wait_for()
        assert font
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_the_buttons_show_when_the_late_data_cannot_be_loaded(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        for pattern in LATE.values():
            page.route(pattern, lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve").wait_for()
        assert page.get_by_role("button", name="Show approvals now").count() == 0
    finally:
        close_page(page)
