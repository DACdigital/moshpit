"""The Discovery composer: Ctrl+Enter while a send is still in flight must not send the message twice.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import shutil
import socket
import threading
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SEND = "**/discovery/messages"
SECOND_S = 5.0  # the window the driver gets to see a second POST, if the page sends one (see the test)
# Two Ctrl+Enter keydowns on the composer, dispatched one after the other inside a single task: React has not
# re-rendered between them, so anything the guard reads from state is still what it was before the first press.
# It returns the text the composer held at dispatch time, so a run where no POST comes can say what the page had.
TWO_KEYDOWNS = """() => {
  const box = document.querySelector("textarea[aria-label='Message']")
  const press = { key: 'Enter', code: 'Enter', ctrlKey: true, bubbles: true, cancelable: true }
  box.dispatchEvent(new KeyboardEvent('keydown', press))
  box.dispatchEvent(new KeyboardEvent('keydown', press))
  return box.value
}"""


@pytest.fixture
def base_url(tmp_path):
    """The demo project served like in the other UI tests. The send POST is answered by the test, not the server:
    a real send would start agents."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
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


def test_ctrl_enter_twice_while_a_send_is_in_flight_sends_once_then_sends_again_once_the_send_is_over(browser, base_url):
    """Hold the first send so it is still in flight, press Ctrl+Enter again, then answer everything: exactly one
    POST may go out. And once that send is over, the next Ctrl+Enter sends again — the guard must not stick.
    The second press issues its POST with the keypress itself; SECOND_S is the bounded window in which that POST
    has to show up, the only way to say "no second POST came"."""
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        box = page.get_by_label("Message")
        box.wait_for()
        posts, held = [], []

        def hold(route):
            if route.request.method != "POST":
                route.continue_()
                return
            posts.append(route.request)  # every send the page issues is counted here...
            held.append(route)  # ...and held, so the first send stays in flight

        def answer_everything():
            while held:
                held.pop(0).fulfill(status=202, content_type="application/json",
                                    body=json.dumps({"started": [], "run_ids": {}}))

        page.route(SEND, hold)
        box.fill("One message, twice")
        box.press("Control+Enter")
        until(lambda: posts, "the first send is on its way", pump=pump(page))
        box.press("Control+Enter")  # the second press, while the first send is still in flight
        try:
            until(lambda: len(posts) >= 2, "a second POST from the second press", wait_s=SECOND_S, pump=pump(page))
        except AssertionError:
            pass  # no second POST: that is what the first act wants
        answer_everything()
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 1, f"two quick Ctrl+Enter presses sent {len(posts)} messages; only one may go out"
        box.fill("A message for after the send is over")  # the send is over: the guard must have released
        box.press("Control+Enter")
        until(lambda: len(posts) >= 2, "the next send once the previous one is over", wait_s=SECOND_S,
              pump=pump(page))
        answer_everything()
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 2, f"the composer sent {len(posts)} messages in total; each send must go out exactly once"
    finally:
        close_page(page)


def test_two_keydowns_in_one_tick_send_once(browser, base_url):
    """Two Ctrl+Enter keydowns in one tick send once. The first handler sets the guard before it awaits, so the
    second keydown of the same tick finds it set. A guard that reads `send.busy` instead would still see false
    here — the state update has not rendered between the two events — and let a second POST out."""
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        box = page.get_by_label("Message")
        box.wait_for()
        posts, held = [], []

        def hold(route):
            if route.request.method != "POST":
                route.continue_()
                return
            posts.append(route.request)  # every send the page issues is counted here...
            held.append(route)  # ...and held, so the test says when it is answered

        page.route(SEND, hold)
        box.fill("Two keydowns, one tick")
        # Wait for React to have the text before the keydowns land: the Send button is enabled only while the
        # composer is not empty (Discovery.tsx:205), so this waits for the state update, not for the DOM. Dispatching
        # before it commits makes the guard's `if (!t) return` right — no POST comes and the test waits out its
        # window for a message that was never sent.
        send = page.get_by_role("button", name="Send")
        send.wait_for()
        until(lambda: send.is_enabled(), "React has the typed text: the Send button is enabled")
        typed = page.evaluate(TWO_KEYDOWNS)  # what the composer held at dispatch time, for a red run to report
        until(lambda: posts, "the first send is on its way", pump=pump(page),
              observe=lambda: {"typed": typed, "alerts": page.get_by_role("alert").all_inner_texts()})
        try:
            until(lambda: len(posts) >= 2, "a second POST from the second keydown", wait_s=SECOND_S,
                  pump=pump(page))
        except AssertionError:
            pass  # no second POST: that is what the guard wants
        while held:
            held.pop(0).fulfill(status=202, content_type="application/json",
                                body=json.dumps({"started": [], "run_ids": {}}))
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 1, f"two Ctrl+Enter keydowns in one tick sent {len(posts)} messages; only one may go out"
    finally:
        close_page(page)


def test_a_failed_send_can_be_sent_again(browser, base_url):
    """A send the backend refuses (500) leaves the composer free: the error is shown where the user acts, the text
    is kept, and the next Ctrl+Enter sends it again. A guard that is not released after a failed send swallows
    that retry."""
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        box = page.get_by_label("Message")
        box.wait_for()
        posts, held = [], []

        def hold(route):
            if route.request.method != "POST":
                route.continue_()
                return
            posts.append(route.request)
            held.append(route)

        page.route(SEND, hold)
        box.fill("The first try fails")
        box.press("Control+Enter")
        until(lambda: posts, "the first send is on its way", pump=pump(page))
        held.pop(0).fulfill(status=500, content_type="application/json",
                            body=json.dumps({"detail": "the crew did not answer"}))
        alert = page.get_by_role("alert")  # shown once the failed send is over: the retry needs that moment
        alert.wait_for()
        assert "the crew did not answer" in alert.inner_text(), f"the failed send showed no reason: {alert.inner_text()!r}"
        box.press("Control+Enter")  # the same message again, while the text is still in the composer
        until(lambda: len(posts) >= 2, "the send after the failure", wait_s=SECOND_S, pump=pump(page))
        held.pop(0).fulfill(status=202, content_type="application/json",
                            body=json.dumps({"started": [], "run_ids": {}}))
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 2, f"the retry after a failed send never went out: {len(posts)} POST in total"
    finally:
        close_page(page)