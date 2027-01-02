"""The message box (toast) goes away while project events keep coming.

Shell re-renders on every project event the SSE stream delivers, which is what a busy project does while agents
work. The box's timer must restart only for a new message — a new number from Shell, the same words included — and
not for every re-render; an error box keeps its longer window. The clock is faked before the load and paused right
after it, so every margin below is an exact number of page-time seconds and none of it depends on the machine; each
project event is waited for through the overview request that proves it landed and the reload it causes. Desktop and
phone. Skipped when playwright, a browser or ui/dist is missing."""

import pytest
from playwright.sync_api import expect

from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import wait_for_frame
from tests.ui_server import serve

DESKTOP = {"width": 1440, "height": 900}
STOPPED = "moshpit:stopped"  # the window event ui/src/api.ts calls STOPPED_EVENT: Shell turns it into a "Saved." box
T0 = 1_760_000_000  # a fixed fake epoch, in seconds: the pause below lands a minute after the install time
RELOAD = f"**/v1/projects/{DEMO_ID}"  # the project detail GET that each event's debounced reload sends


@pytest.fixture
def app_server(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    application = create_app(tmp_path / "m.db", ui_dist=DIST)
    with serve(application) as base:
        yield base, application


def open_with_frozen_clock(browser, base, viewport):  # noqa: F811
    """A page whose timers move only when the test says so. The clock goes in before the load, so the box's timer is
    fake from its first render; the pause comes after the frame wait, so from then on no timer fires unless the test
    steps it and no margin is eaten by the machine."""
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    page.clock.install(time=T0)
    page.goto(f"{base}/#/p/{DEMO_ID}")
    wait_for_frame(page)
    page.clock.pause_at(T0 + 3600)  # the clock also runs with real time: this is ahead however long the load took
    return ctx, page


def say_saved(page, detail):
    """The window event the app dispatches when a save happened during a stop; Shell shows it as a "Saved." box."""
    page.evaluate("([name, d]) => window.dispatchEvent(new CustomEvent(name, { detail: d }))", [STOPPED, detail])


def event_step(page, application, n):
    """One project event and its effect on the page. Shell answers every event at once with the overview request, so
    the overview's response proves the event reached the page and its render armed the reload's 250 ms debounce; the
    reload fires only when the clock steps, and the step ends on that reload's response. Page time moves exactly one
    second per event, and nothing rides on how fast the machine is."""
    with page.expect_response(RELOAD, timeout=10_000):
        with page.expect_response("**/v1/overview", timeout=10_000):  # the event's own overview request: the frame has landed
            application.state.bus.publish({"project_id": DEMO_ID, "kind": "agent", "n": n})
        page.clock.run_for(1000)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_the_saved_toast_goes_away_while_events_keep_coming(app_server, browser, viewport):  # noqa: F811
    base, application = app_server
    ctx, page = open_with_frozen_clock(browser, base, viewport)
    try:
        toast = page.locator(".toast")
        say_saved(page, "run log")
        toast.wait_for()
        for i in range(4):  # a project event per step, one second of page time each: every one re-renders Shell
            event_step(page, application, i)
            if i < 3:
                assert toast.is_visible(), "the box went away before its window while events kept coming"
        # the box's 3.5 s fell inside the last event's steps, so the wait below returns at once; a timer that the
        # events kept restarting is still pending at the paused clock, and the wait then goes red instead of
        # passing on real time
        toast.wait_for(state="detached", timeout=5000)
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_an_error_toast_stays_eight_seconds(app_server, browser, viewport):  # noqa: F811
    base, _ = app_server
    ctx, page = open_with_frozen_clock(browser, base, viewport)
    try:
        page.route("**/v1/stop-all", lambda route: route.abort())  # the stop fails on the network: kill() says so
        page.get_by_role("button", name="Kill the amps").click()  # waits for the overview to load and enable it
        page.get_by_role("button", name="Stop all runs").click()
        toast = page.locator(".toast .errbox")  # the error kind renders the error box
        toast.wait_for()
        for _ in range(7):  # seven seconds of page time: inside the eight
            page.clock.run_for(1000)
        assert toast.is_visible(), "the error box went away before its eight seconds"
        page.clock.run_for(2000)  # nine seconds: past the window, inside nothing
        toast.wait_for(state="detached", timeout=5000)  # the timer fell inside the step above: the wait returns at once
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_new_message_restarts_the_timer(app_server, browser, viewport):  # noqa: F811
    """A new message gets its own full window: the old one's 3.5 s must not end it early."""
    base, _ = app_server
    ctx, page = open_with_frozen_clock(browser, base, viewport)
    try:
        toast = page.locator(".toast")
        say_saved(page, "first")
        toast.wait_for()
        page.clock.run_for(2000)
        say_saved(page, "second")
        expect(toast).to_contain_text("Saved. second")  # the render is React's: the expect waits for it to land
        page.clock.run_for(1000)  # its three seconds: inside the first window, which the new message replaces
        assert toast.is_visible()
        page.clock.run_for(1000)  # four seconds: past where the first message alone would have ended
        assert toast.is_visible(), "the new message did not get a full window: the box went away early"
        page.clock.run_for(2000)  # six seconds: the new message's own 3.5 s are up
        toast.wait_for(state="detached", timeout=5000)
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_the_same_message_twice_restarts_the_timer(app_server, browser, viewport):  # noqa: F811
    """The same words again are a new message: two decisions saved on a stopped project say the same line."""
    base, _ = app_server
    ctx, page = open_with_frozen_clock(browser, base, viewport)
    try:
        toast = page.locator(".toast")
        say_saved(page, "run log")
        toast.wait_for()
        page.clock.run_for(2000)
        say_saved(page, "run log")  # the same line again: the second copy must get its own window
        page.clock.run_for(1000)  # three seconds
        assert toast.is_visible()
        page.clock.run_for(1000)  # four seconds: past where the first window ended; the second ends at 5.5
        assert toast.is_visible(), "the second copy of the same message was cut short by the first window"
        page.clock.run_for(2000)  # six seconds: the second copy's window is up
        toast.wait_for(state="detached", timeout=5000)
    finally:
        ctx.close()
