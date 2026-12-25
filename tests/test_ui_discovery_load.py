"""The Discovery chat and the checks card while their own request is held, fails, or lands after a failure:
a first load shows a loading line, a failed load shows the server's error, a later good load clears it, and a
failed reload keeps the messages and the half-written text already on the screen.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import socket
import threading
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
MESSAGES = "**/discovery/messages"
CHECKS = "**/discovery/checks"
EMPTY_CHAT = "Say what you want to build"
SERVER_MSG = "The database is locked."
FAILED = {"error": {"code": "HTTP_500", "message": SERVER_MSG}}
CHAT = "section.chat"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The demo project served once. The tests answer the chat and checks requests themselves; the database is
    only the demo seed, which has an empty chat and no stuck question."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("discovery-load")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(path, ui_dist=DIST)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    until(lambda: srv.started, "the test server started")
    yield f"http://127.0.0.1:{port}", app
    srv.should_exit = True
    t.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            import shutil

            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_the_chat_shows_a_loading_line_while_the_messages_are_held(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.route(MESSAGES, lambda route: None)  # held: the answer never comes while the test looks
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_label("Message").wait_for()  # the page is up: the discovery data landed
        assert page.get_by_text(EMPTY_CHAT).count() == 0, "the empty chat shows while the messages are loading"
        page.locator(CHAT).get_by_role("status").wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_a_failed_load_shows_the_server_error_and_not_the_empty_chat(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.route(MESSAGES, lambda route: route.fulfill(status=500, json=FAILED))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_label("Message").wait_for()
        assert page.get_by_text(EMPTY_CHAT).count() == 0, "a failed load looks like an empty chat"
        alert = page.locator(CHAT).get_by_role("alert")
        alert.wait_for()
        assert SERVER_MSG in alert.inner_text(), f"the server's message is not shown: {alert.inner_text()!r}"
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_a_later_good_load_shows_the_messages_and_the_error_is_gone(browser, server, width):
    base_url, app = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        state = {"fail": True}

        def answer(route):
            if state["fail"]:
                route.fulfill(status=500, json=FAILED)
            else:
                route.fulfill(json={"items": [{"id": "m1", "from": "agent", "role": "analyst",
                                               "text": "The analyst says hello."}],
                                    "pending_questions": []})

        page.route(MESSAGES, answer)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_label("Message").wait_for()
        assert page.get_by_text(EMPTY_CHAT).count() == 0, "the failed load looks like an empty chat"
        alert = page.locator(CHAT).get_by_role("alert")
        alert.wait_for()
        assert SERVER_MSG in alert.inner_text()
        state["fail"] = False
        app.state.bus.publish({"kind": "discovery", "project_id": DEMO_ID})  # a live event: the screen loads again
        page.get_by_text("The analyst says hello.").wait_for()
        assert alert.count() == 0, "the error stays after a good load"
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_a_failed_reload_keeps_the_messages_and_the_half_written_text(browser, server, width):
    base_url, app = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        state = {"fail": False, "served": 0}

        def answer(route):
            if state["fail"]:
                state["served"] += 1
                route.fulfill(status=500, json=FAILED)
            else:
                route.fulfill(json={"items": [{"id": "m1", "from": "human", "text": "The first message."}],
                                    "pending_questions": []})

        page.route(MESSAGES, answer)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text("The first message.").wait_for()
        page.get_by_label("Message").fill("half written")
        state["fail"] = True
        app.state.bus.publish({"kind": "discovery", "project_id": DEMO_ID})  # a live event: the screen loads again
        until(lambda: state["served"] >= 1, "the reload after the live event", pump=pump(page))
        page.wait_for_timeout(500)  # the window in which a failed reload could take something away
        assert page.get_by_text("The first message.").count() == 1, "the failed reload took away the messages"
        assert page.get_by_label("Message").input_value() == "half written", "the reload took away the text"
        assert page.get_by_text(EMPTY_CHAT).count() == 0
        assert page.locator(CHAT).get_by_role("alert").count() == 0, "a failed reload shows an error over the messages"
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_the_checks_card_shows_loading_while_its_request_is_held(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.route(CHECKS, lambda route: None)  # held: the answer never comes while the test looks
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text(EMPTY_CHAT).wait_for()  # the chat landed: the page is up
        card = page.locator("section.card").filter(has=page.get_by_role("heading", name="Checks"))
        assert card.get_by_text("Checks run on the brief").count() == 0, \
            "the checks card shows its empty state while the checks are loading"
        card.get_by_role("status").wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_an_empty_chat_still_says_say_what_you_want_to_build(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text(EMPTY_CHAT).wait_for()
        assert page.locator(CHAT).get_by_role("status").count() == 0, "the chat stays in the loading line"
    finally:
        close_page(page)