"""The first load of a project: the page under the top bar shows when the project's detail has answered or failed, or
after a limit, so the chips the detail brings move no button. A later reload takes nothing away.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from moshpit import db
from tests.test_ui_card_buttons import HOLD_FONT_LIMIT, SIZES
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until
from tests.test_ui_discovery_send import DIST

DETAIL = re.compile(rf"/v1/projects/{DEMO_ID}$")


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = ?", (DEMO_ID,))
    conn.commit()
    conn.close()
    built = create_app(path, ui_dist=DIST)
    with serve(built) as base:
        yield base, built


class Detail(list):
    """The requests for the project's detail: held (they are the list) until `let_in`, which also answers every later
    one. The app asks again shortly after it starts and drops the first answer, so one request is not enough."""

    answer = None

    def __call__(self, route):
        if self.answer:
            self.answer(route)
        else:
            self.append(route)

    def let_in(self, answer=lambda route: route.continue_()):
        self.answer = answer
        for route in self:
            answer(route)


def _open(browser, base, size, held, where=f"p/{DEMO_ID}/discovery"):
    """Open the page with the project's detail held; the page's own limit runs when the test says so."""
    page = browser.new_page(viewport=SIZES[size])
    page.add_init_script(HOLD_FONT_LIMIT)
    page.route(DETAIL, held)
    page.goto(f"{base}/#/{where}")
    return page


def _send(page):
    return page.get_by_role("button", name="Send", exact=True, include_hidden=True)  # also while held


def _box(page):
    return page.get_by_role("textbox", name="Message")


def _arrived(page):
    """The project's detail is on the screen: a chip of the top bar, or on a phone the mode in the strip."""
    page.locator(".top .chip:has-text('Seats'), .strip-words span").first.wait_for()


def _drawn(page):
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def _place(page):
    button = _send(page)
    return button.evaluate("e => e.getBoundingClientRect().top + window.scrollY") if button.is_visible() else None


@pytest.mark.parametrize("size", SIZES)
def test_a_button_shows_only_where_it_stays_once_the_detail_is_in(browser, app, size):  # noqa: F811
    held = Detail()
    page = _open(browser, app[0], size, held)
    try:
        page.get_by_text("Loading the project...").wait_for()
        page.locator(".top > .ttl, .main .ptitle", has_text="demo-shop").wait_for()  # the project list already knows the name
        _send(page).wait_for(state="attached")  # the page has loaded its own data meanwhile
        _drawn(page)
        assert _place(page) is None and held
        held.let_in()
        _send(page).wait_for()
        first = _place(page)
        _arrived(page)
        page.wait_for_function("document.fonts.status === 'loaded'")
        _drawn(page)
        assert _place(page) == first
    finally:
        close_page(page)


def test_a_detail_that_is_later_than_the_limit_does_not_hide_the_page(browser, app):  # noqa: F811
    held = Detail()
    page = _open(browser, app[0], "phone", held)
    try:
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
        page.evaluate("window.fontLimit.forEach(run => run())")
        _box(page).wait_for()
        _box(page).fill("the detail hangs")
        held.let_in()
        _arrived(page)
        assert _box(page).input_value() == "the detail hangs"
    finally:
        close_page(page)


def test_a_detail_that_fails_draws_the_page(browser, app):  # noqa: F811
    held = Detail()
    page = _open(browser, app[0], "desktop", held)
    try:
        until(lambda: held, "the detail was asked for", observe=lambda: len(held), pump=pump(page))
        held.let_in(lambda route: route.fulfill(status=500, body="no"))
        _box(page).wait_for()
    finally:
        close_page(page)


def test_a_button_waits_for_the_overview_and_its_warning_too(browser, app):  # noqa: F811
    held = Detail()
    page = browser.new_page(viewport=SIZES["laptop"])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route("**/v1/overview", held)
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery")
        page.locator(".top .chip", has_text="Seats").wait_for()
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
        warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
        held.let_in(lambda route: route.fulfill(json=route.fetch().json() | {"sandbox": warning}))
        _send(page).wait_for()
        first = _place(page)
        page.locator(".sandbox-warn").wait_for()
        page.wait_for_function("document.fonts.status === 'loaded'")
        _drawn(page)
        assert _place(page) == first
    finally:
        close_page(page)


def test_the_project_after_a_failed_one_is_waited_for_too(browser, app):  # noqa: F811
    held = Detail()
    page = browser.new_page(viewport=SIZES["desktop"])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        with page.expect_response(re.compile(r"/v1/projects/no-such$")):
            page.goto(f"{app[0]}/#/p/no-such/discovery")
        page.locator(".page").wait_for(state="attached")
        _drawn(page)
        page.route(DETAIL, held)
        page.evaluate(f"location.hash = '#/p/{DEMO_ID}/discovery'")
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
    finally:
        close_page(page)


def test_a_project_that_failed_before_is_waited_for_again(browser, app):  # noqa: F811
    held = Detail()
    page = browser.new_page(viewport=SIZES["desktop"])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route(DETAIL, lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery")
        _box(page).wait_for()
        page.evaluate("location.hash = '#/new'")
        page.get_by_role("heading", name="New project").first.wait_for()
        page.route(DETAIL, held)
        page.evaluate(f"location.hash = '#/p/{DEMO_ID}/discovery'")
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
    finally:
        close_page(page)


def test_a_failure_that_arrives_after_the_project_was_left_is_not_kept(browser, app):  # noqa: F811
    """The app asks for the detail twice at the start. One ask fails while the project is open, the other only after it
    was left: the next visit still waits for its own answer."""
    asks = []
    page = browser.new_page(viewport=SIZES["desktop"])
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route(DETAIL, asks.append)
        page.goto(f"{app[0]}/#/p/{DEMO_ID}/discovery")
        until(lambda: len(asks) == 2, "both first asks", observe=lambda: len(asks), pump=pump(page))
        asks[1].fulfill(status=500, body="no")
        _box(page).wait_for()
        page.evaluate("location.hash = '#/new'")
        page.get_by_role("heading", name="New project").first.wait_for()
        with page.expect_response(DETAIL) as late:
            asks[0].fulfill(status=500, body="late")
        late.value.finished()
        _drawn(page)
        page.route(DETAIL, Detail())
        page.evaluate(f"location.hash = '#/p/{DEMO_ID}/discovery'")
        _send(page).wait_for(state="attached")
        _drawn(page)
        assert _place(page) is None
    finally:
        close_page(page)


def test_a_later_reload_takes_nothing_away(browser, app):  # noqa: F811
    base, built = app
    held, answered = Detail(), []
    page = browser.new_page(viewport=SIZES["desktop"])
    page.on("response", lambda r: answered.append(r.url) if DETAIL.search(r.url) else None)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/discovery")
        _box(page).wait_for()
        _box(page).fill("half a sentence")
        until(lambda: len(answered) == 2, "both first requests answered", observe=lambda: len(answered), pump=pump(page))
        page.route(DETAIL, held)
        until(lambda: built.state.bus._subs, "the page listens for events", observe=lambda: built.state.bus._subs,
              pump=pump(page))
        # once: every event starts the app's short pause before it asks again anew
        built.state.bus.publish({"kind": "project", "project_id": DEMO_ID})
        until(lambda: held, "the detail was asked for again", observe=lambda: len(held), pump=pump(page))
        _drawn(page)
        assert _box(page).is_visible() and _box(page).input_value() == "half a sentence"
        assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Message"
    finally:
        close_page(page)


def test_a_page_without_a_project_does_not_wait(browser, app):  # noqa: F811
    held = Detail()
    page = _open(browser, app[0], "desktop", held, where="new")
    try:
        page.get_by_role("heading", name="New project").first.wait_for()
        assert not held
    finally:
        close_page(page)
