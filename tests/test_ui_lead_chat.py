"""The Chat page: the person's words and the lead's answers, what became of a message, and the box to write in.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import shutil
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
WIDE = {"width": 1280, "height": 800}
MESSAGES = "**/chat/messages"
START = f"**/v1/projects/{DEMO_ID}/lead"
TWO_CLICKS = """(b) => { b.click(); b.click() }"""  # inside one task: React has not re-rendered between them
NUMBERS = {"phase": "build", "tasks": {"done": 12, "building": 1, "stuck": 1, "cancelled": 3},
           "scenarios": {"pass": 9, "total": 11}, "waiting_for_person": 2, "stuck": ["T-7"]}


def put(app, mid: str, who: str, text: str, state: str | None = None, *, asks: int = 0, run: str | None = None,
        reply_to: str | None = None, numbers: dict | None = None) -> None:
    conn = db.connect(app.state.db_path)
    conn.execute("INSERT INTO chat_message (id, project_id, who, text, created_at, reply_to, state, asks, run_id, numbers)"
                 " VALUES (?,?,?,?,?,?,?,?,?,?)", (mid, DEMO_ID, who, text, db.now(), reply_to, state, asks, run,
                                                   json.dumps(numbers) if numbers else None))
    conn.commit()
    conn.close()


@pytest.fixture
def server(tmp_path):
    """The demo project with an empty chat. No request of these tests may reach the real send or start routes: they
    would start an agent. `open_page` answers both."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)  # dispatch paused: the server gives no seeded message to a lead, so no agent starts
    conn.execute("INSERT INTO dispatch_state (project_id, paused_by, paused_reason, paused_at) VALUES (?,'test','test',?)",
                 (DEMO_ID, db.now()))
    conn.commit()
    conn.close()
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        yield base, app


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


@pytest.fixture
def open_page(browser, server):
    """Opens the Chat page. `posts` gets ("send", body) and ("start", None); `refuse` makes a send fail."""
    pages = []

    def make(viewport=PHONE, *, lead: bool | None = None, refuse: bool = False, ready: str | None = None):
        context = browser.new_context(viewport=viewport)
        page = context.new_page()
        posts = []

        def messages(route):
            if route.request.method == "POST":
                posts.append(("send", json.loads(route.request.post_data)))
                if refuse:
                    return route.fulfill(status=500, json={"error": {"code": "BOOM", "message": "It was not saved."}})
                put(server[1], f"new{len(posts)}", "person", posts[-1][1]["text"], "saved")
                return route.fulfill(status=201, json={"id": f"new{len(posts)}"})
            response = route.fetch()
            body = response.json()
            if lead is not None:
                body["lead"] = lead
            route.fulfill(response=response, json=body)

        def start(route):
            posts.append(("start", None))
            route.fulfill(status=201, json={"run_id": "R-1", "started": True, "state": "running", "reason": None})

        page.route(MESSAGES, messages)
        page.route(START, start)
        pages.append(page)
        page.goto(f"{server[0]}/#/p/{DEMO_ID}/chat")
        page.get_by_role("textbox", name="Message").wait_for()
        if ready:
            page.get_by_text(ready).first.wait_for()
        return page, posts

    yield make
    for page in pages:
        close_page(page)


def box(page):
    return page.get_by_role("textbox", name="Message")


def message(page, text: str):
    return page.locator(".msg", has_text=text)


def test_an_empty_chat_says_what_to_do(open_page):
    page, _ = open_page(ready="Talk to the lead")

    assert page.locator(".msg").count() == 0


def test_an_answer_shows_who_gave_it_and_the_state_it_came_from(open_page, server):
    put(server[1], "q", "person", "What is the state?", "answered")
    put(server[1], "a", "lead", "Nearly done.\n\n**One** thing is stuck.", reply_to="q", numbers=NUMBERS)
    page, _ = open_page(ready="Nearly done.")

    answer = message(page, "Nearly done.")
    assert "LEAD" in answer.inner_text().upper()
    assert answer.locator(".bub b").inner_text() == "One"
    chips = answer.locator(".looked a").all_inner_texts()
    assert [c.lower() for c in chips] == ["12 of 14 tasks", "9 of 11 scenarios", "2 waiting for you", "1 stuck"]
    assert [a.get_attribute("href").rsplit("/", 1)[1] for a in answer.locator(".looked a").all()] == \
        ["roadmap", "outcomes", "approvals", "roadmap"]
    assert "state at" in answer.inner_text().lower()


def test_a_saved_message_without_a_lead_offers_to_start_one_once(open_page, server):
    put(server[1], "q", "person", "Why so long?", "saved")
    page, posts = open_page(ready="Why so long?")

    button = message(page, "Why so long?").get_by_role("button", name="Start the lead")
    assert button.bounding_box()["height"] >= 44
    button.evaluate(TWO_CLICKS)
    until(lambda: posts, "the start", pump=pump(page))
    page.wait_for_timeout(500)  # the window for a second POST from the second click

    assert posts == [("start", None)]


def test_one_button_starts_the_lead_for_all_saved_messages(open_page, server):
    put(server[1], "q", "person", "First", "saved")
    put(server[1], "r", "person", "Second", "saved")
    page, _ = open_page(ready="Second")

    assert page.locator(".msg").get_by_role("button", name="Start the lead").count() == 1
    assert message(page, "Second").get_by_role("button", name="Start the lead").count() == 1


def test_a_saved_message_with_a_lead_on_its_way_offers_nothing(open_page, server):
    put(server[1], "q", "person", "Why so long?", "saved")
    page, _ = open_page(lead=True, ready="Why so long?")

    assert "Saved" in message(page, "Why so long?").inner_text()
    assert page.get_by_role("button", name="Start the lead").count() == 0


def test_what_became_of_a_message_is_said_under_it(open_page, server):
    put(server[1], "q", "person", "With it now", "with_lead", run="R-9")
    put(server[1], "r", "person", "Left alone", "with_lead", asks=2, run="R-9")
    put(server[1], "s", "person", "Done with", "answered")
    page, _ = open_page(lead=True, ready="Done with")

    assert "With the lead" in message(page, "With it now").inner_text()
    left = message(page, "Left alone")
    assert "No answer yet" in left.inner_text()
    assert left.get_by_role("link", name="Open the run").get_attribute("href").endswith(f"/p/{DEMO_ID}/runs/R-9")
    assert message(page, "Done with").locator(".delivery").count() == 0


def test_two_clicks_on_send_make_one_message(open_page):
    page, posts = open_page(ready="Talk to the lead")
    box(page).fill("How far are we?")

    page.get_by_role("button", name="Send").evaluate(TWO_CLICKS)
    message(page, "How far are we?").wait_for()
    page.wait_for_timeout(500)

    assert posts == [("send", {"text": "How far are we?"})]


def test_ctrl_enter_sends_and_clears_the_box(open_page):
    page, posts = open_page(ready="Talk to the lead")
    box(page).fill("  How far are we?  ")

    box(page).press("Control+Enter")
    message(page, "How far are we?").wait_for()
    page.wait_for_timeout(500)

    assert posts == [("send", {"text": "How far are we?"})]
    assert box(page).input_value() == ""


def test_a_send_that_fails_keeps_the_words(open_page):
    page, _ = open_page(refuse=True, ready="Talk to the lead")
    box(page).fill("Do not lose me")

    page.get_by_role("button", name="Send").click()
    page.get_by_text("It was not saved.").wait_for()

    assert box(page).input_value() == "Do not lose me"


def test_an_answer_appears_on_its_event(open_page, server):
    put(server[1], "q", "person", "Still there?", "with_lead", run="R-9")
    page, _ = open_page(lead=True, ready="Still there?")
    put(server[1], "a", "lead", "Still here.", reply_to="q", numbers=NUMBERS)

    server[1].state.bus.publish({"kind": "chat", "project_id": DEMO_ID, "run_id": None})

    page.get_by_text("Still here.").wait_for()


@pytest.mark.parametrize("viewport", [PHONE, WIDE], ids=["phone", "wide"])
def test_a_long_chat_opens_at_its_end_with_the_box_on_screen(open_page, server, viewport):
    for n in range(30):
        put(server[1], f"m{n}", "person", f"Line number {n}.", "answered")
    page, _ = open_page(viewport, ready="Line number 29.")

    def on_screen(locator) -> bool:
        r = locator.bounding_box()
        return r["y"] >= 0 and r["y"] + r["height"] <= viewport["height"]

    until(lambda: on_screen(page.get_by_text("Line number 29.")), "the newest line", pump=pump(page))
    assert on_screen(box(page)) and on_screen(page.get_by_role("button", name="Send"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if viewport == PHONE:  # above the tab bar, not under it
        bar = page.locator("nav.tabbar").bounding_box()
        send = page.get_by_role("button", name="Send").bounding_box()
        line = page.get_by_text("Line number 29.").bounding_box()
        assert send["y"] + send["height"] <= bar["y"] and line["y"] + line["height"] <= box(page).bounding_box()["y"]


def test_the_phone_bar_has_chat_and_the_menu_keeps_runs(open_page):
    page, _ = open_page(ready="Talk to the lead")

    bar = page.locator("nav.tabbar")
    assert [t.upper() for t in bar.locator("a, button").all_inner_texts()][:2] == ["HOME", "CHAT"]
    assert bar.get_by_role("link", name="Runs").count() == 0
    bar.get_by_role("button", name="More").click()
    side = page.locator("#side")
    side.get_by_role("link", name="Runs").wait_for()
    assert side.get_by_role("link", name="Chat").count() == 1


def test_a_reader_who_scrolled_up_on_a_phone_is_not_moved(open_page, server):
    for n in range(30):
        put(server[1], f"m{n}", "person", f"Line number {n}.", "answered")
    page, _ = open_page(ready="Line number 29.")
    until(lambda: page.evaluate("window.scrollY") > 0, "the jump to the end", pump=pump(page))
    page.evaluate("window.scrollTo(0, 0)")
    put(server[1], "a", "lead", "A later answer.", numbers=NUMBERS)

    server[1].state.bus.publish({"kind": "chat", "project_id": DEMO_ID, "run_id": None})
    page.get_by_text("A later answer.").wait_for(state="attached")
    page.wait_for_timeout(500)

    assert page.evaluate("window.scrollY") == 0


@pytest.mark.parametrize("theme", ["jacket", "neon"])
def test_the_leads_band_name_is_as_readable_as_the_name_beside_it(open_page, server, theme):
    put(server[1], "a", "lead", "Here.", numbers=NUMBERS)
    page, _ = open_page(ready="Here.")
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)

    colour = "e => getComputedStyle(e).color"
    who = message(page, "Here.").locator(".who")

    assert who.locator(".band").evaluate(colour) == who.evaluate(colour)


@pytest.mark.parametrize("viewport", [PHONE, WIDE], ids=["phone", "wide"])
def test_a_sent_message_is_shown_in_a_chat_that_is_full(open_page, server, viewport):
    for n in range(200):  # as many as the page gets: the next one pushes the oldest out
        put(server[1], f"m{n}", "person" if n % 2 == 0 else "lead", f"Line number {n}.", "answered" if n % 2 == 0 else None)
    page, _ = open_page(viewport, ready="Line number 199.")
    page.wait_for_timeout(500)
    page.evaluate("() => { window.scrollTo(0, 0); document.querySelector('.chat .log').scrollTop = 0 }")
    box(page).fill("The newest words.")

    box(page).press("Control+Enter")
    sent = page.locator(".msg .bub", has_text="The newest words.")
    sent.wait_for()

    def shown() -> bool:
        r = sent.bounding_box()
        return r["y"] >= 0 and r["y"] + r["height"] <= viewport["height"]

    until(shown, "the sent message on screen", pump=pump(page))
