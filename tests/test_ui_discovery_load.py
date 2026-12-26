"""The Discovery chat and the checks card while their own request is held, fails, or lands after a failure:
a first load shows a loading line, a failed load shows the server's error, a later good load clears it, and a
failed reload keeps the messages and the half-written text already on the screen.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump, wait_for_frame
from tests.ui_server import serve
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
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("discovery-load")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        yield base, app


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
        state = {"fail": False}

        def answer(route):
            if state["fail"]:
                route.fulfill(status=500, json=FAILED)
            else:
                route.fulfill(json={"items": [{"id": "m1", "from": "human", "text": "The first message."}],
                                    "pending_questions": []})

        page.route(MESSAGES, answer)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text("The first message.").wait_for()
        page.get_by_label("Message").fill("half written")
        state["fail"] = True
        with page.expect_response(MESSAGES) as failed:
            app.state.bus.publish({"kind": "discovery", "project_id": DEMO_ID})  # a live event: the screen loads again
        failed.value.finished()
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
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


@pytest.mark.parametrize("width", [360, 390], ids=["narrow", "phone"])
def test_the_message_box_stays_in_place_when_an_empty_chat_loads_on_a_phone(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        held = []
        state = {"answering": False}

        def answer(route):
            # the screen loads once more about 250 ms after mount (the live effect in useAsync), so a chat request
            # can arrive after the drain below; one held forever leaves the chat loading. Once the empty chat should
            # load, every request is answered, the held ones and the later ones alike.
            if state["answering"]:
                route.fulfill(json={"items": [], "pending_questions": []})
            else:
                held.append(route)

        page.route(MESSAGES, answer)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.locator(CHAT).get_by_role("status").wait_for()
        box = page.get_by_label("Message")

        def place():  # inside the chat card, read in one go: the page above the card loads on its own
            return box.evaluate(f"e => e.getBoundingClientRect().y - e.closest('{CHAT}').getBoundingClientRect().y")

        before = place()
        until(lambda: held, "the chat request is held", pump=pump(page))
        state["answering"] = True
        while held:
            held.pop(0).fulfill(json={"items": [], "pending_questions": []})
        page.get_by_text(EMPTY_CHAT).wait_for()
        assert place() == before, "the message box moved when the empty chat loaded"
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_try_again_in_the_error_loads_the_chat(browser, server, width):
    base_url, _ = server
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        failed = []

        def fails_until_a_press(route):
            # not until the button is pressed: the screen loads once more about 250 ms after mount (the live effect
            # in useAsync), and that reload could then succeed and take the button with it, before the press lands
            if route.request.frame.evaluate("window.pressed === true"):
                route.fulfill(json={"items": [{"id": "m1", "from": "human", "text": "The first message."}],
                                    "pending_questions": []})
            else:
                failed.append(1)
                route.fulfill(status=500, json=FAILED)

        page.add_init_script("document.addEventListener('click', () => { window.pressed = true }, true)")
        page.route(MESSAGES, fails_until_a_press)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        alert = page.locator(CHAT).get_by_role("alert")
        alert.wait_for()
        # the screen loads once more by itself right after it opens: after that one, only the button loads again
        until(lambda: len(failed) == 2, "the second load by itself", pump=pump(page))
        wait_for_frame(page)
        alert.get_by_role("button", name="Try again").press("Enter")  # a key: the page above may still shift
        page.get_by_text("The first message.").wait_for()
        assert alert.count() == 0, "the error stays after a good load"
    finally:
        close_page(page)
