"""The Discovery composer: Ctrl+Enter while a send is still in flight must not send the message twice.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import shutil
import socket
import threading
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SEND = "**/discovery/messages"
SECOND_S = 5.0  # the window the driver gets to see a second POST, if the page sends one (see the test)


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
        until(lambda: posts, "the first send is on its way")
        box.press("Control+Enter")  # the second press, while the first send is still in flight
        try:
            until(lambda: len(posts) >= 2, "a second POST from the second press", wait_s=SECOND_S)
        except AssertionError:
            pass  # no second POST: that is what the first act wants
        answer_everything()
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 1, f"two quick Ctrl+Enter presses sent {len(posts)} messages; only one may go out"
        box.fill("A message for after the send is over")  # the send is over: the guard must have released
        box.press("Control+Enter")
        until(lambda: len(posts) >= 2, "the next send once the previous one is over", wait_s=SECOND_S)
        answer_everything()
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")
        assert len(posts) == 2, f"the composer sent {len(posts)} messages in total; each send must go out exactly once"
    finally:
        close_page(page)