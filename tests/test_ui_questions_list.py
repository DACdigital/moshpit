"""The Open questions screen with an approval that carries a questions list (the AskUserQuestion shape): one card
for the whole list, every question with its options and one answer box each; Answer sends one dict through the
existing decide call and the agent gets one recorded decision per question. The Approvals screen points to that one
list and has no second answer box of its own.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# The shape an AskUserQuestion tool call stores (workers/claude.py _questions): text, multi, options. The second
# question has no options, so a question without any works like one with them.
QUESTIONS = [
    {"text": "Which database should we use?", "multi": False, "options": ["SQLite", "Postgres"]},
    {"text": "Which port does it listen on?", "multi": False, "options": []},
]
ANSWERS = {"Which database should we use?": "SQLite", "Which port does it listen on?": "9090"}
DECIDE_URL = re.compile(r"/approvals/[^/]+/decide$")
LIST_URL = re.compile(r"/approvals\?")


@pytest.fixture
def serve(tmp_path):
    """serve(raises=None) -> (base_url, db path, the raised approvals). Every call is a new app and database.
    `raises` is the list of payloads; the default is the one questions-list approval the other tests answer."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    servers: list = []

    def make(raises=None, role="backend-dev"):
        tmp = tmp_path / f"s{len(servers)}"
        path = tmp / "m.db"
        seed_demo(path, tmp / "repo")
        conn = db.connect(path)
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")  # leave only our questions
        conn.commit()
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = ? LIMIT 1",
                             (DEMO_ID, role)).fetchone()["id"]
        made = [approvals.raise_gate(conn, EventBus(), DEMO_ID, "stuck", "Question: ask", role=role, agent_id=agent,
                                     payload=p).approval for p in (raises if raises is not None else [{"questions": QUESTIONS}])]
        conn.close()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
        servers.append((server, t))
        return f"http://127.0.0.1:{port}", path, made

    yield make
    for server, t in servers:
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


def loaded(page):
    """The list is on screen and has settled. The screen asks for the list twice while it opens (the second time
    250 ms after the first, and the first answer is dropped): a card shown before that is replaced and loses what
    was typed into it."""
    page.wait_for_function("performance.getEntriesByType('resource').filter(e => /\\/approvals\\?/.test(e.name)).length >= 2")
    page.locator("article.pass").first.wait_for()


def row(path, aid):
    conn = db.connect(path)
    try:
        return approvals.get(conn, DEMO_ID, aid)
    finally:
        conn.close()


def test_a_questions_list_approval_is_one_card_answered_with_one_dict_per_question(browser, serve):
    base_url, path, raised = serve()
    made = raised[0]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        cards = page.locator("article.pass")
        until(lambda: cards.count() == 1, "one card for the whole list", pump=pump(page))  # every question inside it
        card = cards.first
        assert card.get_attribute("aria-label").startswith("Questions")
        text = card.inner_text()
        for q in QUESTIONS:
            assert q["text"] in text
        # the options of the first question
        until(lambda: card.get_by_role("button", name="SQLite").count() == 1, "one SQLite option", pump=pump(page))
        until(lambda: card.get_by_role("button", name="Postgres").count() == 1, "one Postgres option", pump=pump(page))
        assert "Needs you because: the agent did not say what kind of question this is" in text  # the same reason line a single question shows
        boxes = card.get_by_role("textbox")
        until(lambda: boxes.count() == 2, "one answer box per question", pump=pump(page))
        answer = card.get_by_role("button", name="Answer")
        assert answer.is_disabled()  # one answer each: nothing is sent before every question has one
        card.get_by_role("button", name="SQLite").click()  # an option fills its question's box
        assert boxes.nth(0).input_value() == "SQLite"
        assert answer.is_disabled()  # the second question still has no answer
        boxes.nth(1).fill("9090")
        assert not answer.is_disabled()
        sent = []
        page.on("request", lambda r: sent.append(r) if DECIDE_URL.search(r.url) else None)
        answer.click()
        page.get_by_text("Which database should we use?").wait_for(state="detached")
        assert len(sent) == 1  # one decide call for the whole list
        body = json.loads(sent[0].post_data)
        assert body["outcome"] == "answer"
        assert body["answer"] == ANSWERS  # one dict: every question text to its own answer
        got = row(path, made["id"])
        assert got["status"] == "answered" and got["answer"] == ANSWERS
        # the agent gets both: one recorded decision per question, each with its own answer
        items = page.request.get(f"{base_url}/v1/projects/{DEMO_ID}/decisions").json()["items"]
        mine = sorted((d["question"], d["answer"]) for d in items if d.get("approval_id") == made["id"])
        assert mine == sorted(ANSWERS.items())
    finally:
        close_page(page)


def test_the_approvals_screen_points_a_questions_list_to_the_one_list(browser, serve):
    base_url, _, _ = serve()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        link = page.get_by_text("1 agent question waits for your answer in Open questions")
        link.wait_for()  # the screen says where the question is answered instead of showing an answer box of its own
        assert page.get_by_role("textbox").count() == 0  # no second answer box here
        link.click()
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        until(lambda: page.locator("article.pass").count() == 1, "the card lands on the one list", pump=pump(page))
    finally:
        close_page(page)


def test_degenerate_questions_payloads_are_not_answered_as_questions(browser, serve):
    """A questions payload that is not a list of questions is not a questions card: an empty list or a wrong type
    keeps its own pass on Approvals. Inside a list: options that are not a list give no option buttons, a blank
    question text gets no box, and a card with nothing to answer cannot be answered."""
    base_url, _, raised = serve(raises=[
        {"questions": []},  # an empty list: no questions
        {"questions": "not a list"},  # a wrong type: no questions
        {"questions": [{"text": "Only text question?", "multi": False, "options": "no"}]},  # options not a list
        {"questions": [{"text": "", "multi": False, "options": []},
                       {"text": "Real question?", "multi": False, "options": ["Yes"]}]},  # one blank question
        {"questions": [{"text": "", "multi": False, "options": []}]},  # only a blank question
    ])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        # the two payloads without questions are not cards here
        until(lambda: page.locator("article.pass").count() == 3, "three cards", pump=pump(page))
        only = page.locator("article.pass", has_text="Only text question?")
        until(lambda: only.get_by_role("textbox").count() == 1, "one answer box in that card", pump=pump(page))
        # Answer and Reject: options that are not a list give none
        until(lambda: only.get_by_role("button").count() == 2, "two buttons", pump=pump(page))
        real = page.locator("article.pass", has_text="Real question?")
        # the blank question gets no box of its own
        until(lambda: real.get_by_role("textbox").count() == 1, "one answer box", pump=pump(page))
        blank = page.locator('article.pass[aria-label="Questions"]')
        until(lambda: blank.count() == 1, "the blank card", pump=pump(page))
        assert blank.get_by_role("textbox").count() == 0  # the card above is the proof it is on the screen
        assert blank.get_by_role("button", name="Answer").is_disabled()
        # the two payloads without questions keep their own pass on Approvals, with their own answer box
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        # the note only exists on the Approvals screen: it proves the questions screen is gone before counting,
        # because the stale questions screen also has exactly two answer boxes
        page.get_by_text("3 agent questions wait for your answer in Open questions").wait_for()
        until(lambda: page.get_by_role("textbox").count() == 2, "the two answer boxes", pump=pump(page))
        assert raised[0]["status"] == "open" and raised[1]["status"] == "open"
    finally:
        close_page(page)


def test_a_refused_list_answer_stays_on_the_screen_with_the_reason(browser, serve):
    base_url, _, _ = serve()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        page.route(DECIDE_URL, lambda route: route.fulfill(
            status=409, headers={"content-type": "application/json"},
            body='{"error": {"code": "ALREADY_DECIDED", "message": "Already decided."}}'))
        card = page.locator("article.pass").first
        card.get_by_role("button", name="SQLite").click()
        card.get_by_role("textbox").nth(1).fill("9090")
        card.get_by_role("button", name="Answer").click()
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert alert.inner_text().strip().endswith("Already decided. The list is refreshed.")
        card.get_by_role("button", name="SQLite").wait_for()  # the card and what was typed stay on the screen
        assert card.get_by_role("textbox").nth(0).input_value() == "SQLite"
    finally:
        close_page(page)


def test_a_list_answer_is_not_sent_twice(browser, serve):
    base_url, path, raised = serve()
    made = raised[0]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        held, sent = [], []
        page.route(DECIDE_URL, lambda route: held.append(route))
        page.on("request", lambda r: sent.append(r.url) if DECIDE_URL.search(r.url) else None)
        card = page.locator("article.pass").first
        card.get_by_role("button", name="SQLite").click()
        card.get_by_role("textbox").nth(1).fill("9090")
        button = card.get_by_role("button", name="Answer")
        button.click()
        until(lambda: held, "the answer request is on its way", pump=pump(page))
        assert button.is_disabled() and card.get_by_role("button", name="Reject").is_disabled()
        button.click(force=True)  # a second click on a disabled button sends nothing
        held[0].continue_()
        page.get_by_text("Which database should we use?").wait_for(state="detached")
        assert len(sent) == 1
        assert row(path, made["id"])["answer"] == ANSWERS
    finally:
        close_page(page)


def test_a_questions_list_can_be_rejected_with_a_note(browser, serve):
    base_url, path, raised = serve()
    made = raised[0]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        loaded(page)
        card = page.locator("article.pass").first
        card.get_by_role("button", name="Reject").click()
        dlg = page.get_by_role("dialog", name="Reject these questions")
        assert "The agent gets your note and no answers." in dlg.inner_text()
        dlg.get_by_label("Note").fill("Not needed now")
        dlg.get_by_role("button", name="Reject").click()
        page.get_by_text("Which database should we use?").wait_for(state="detached")
        got = row(path, made["id"])
        assert got["status"] == "rejected" and got["decision_note"] == "Not needed now"
    finally:
        close_page(page)

def test_a_pick_several_question_keeps_every_pick_and_a_second_click_removes_one(browser, serve):
    text = "Which browsers?"
    base_url, path, raised = serve(raises=[{"questions": [
        {"text": text, "multi": True, "options": ["Chrome", "Firefox", "Safari, desktop"]}]}])
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        loaded(page)
        card = page.locator("article.pass").first
        assert "Pick one or more" in card.inner_text()
        box = card.get_by_role("textbox")

        def click(name):
            card.get_by_role("button", name=name).click()

        def pressed():
            return card.locator("button[aria-pressed=true]").all_text_contents()  # the style upper-cases inner_text

        click("Chrome")
        click("Safari, desktop")  # an option with a comma in it stays one pick
        click("Firefox")
        assert box.input_value() == "Chrome, Safari, desktop, Firefox"
        assert pressed() == ["Chrome", "Firefox", "Safari, desktop"]
        click("Safari, desktop")
        assert box.input_value() == "Chrome, Firefox"
        click("Chrome")
        assert box.input_value() == "Firefox" and pressed() == ["Firefox"]
        click("Firefox")
        assert box.input_value() == "" and card.get_by_role("button", name="Answer").is_disabled()
        click("Chrome")
        click("Firefox")
        card.get_by_role("button", name="Answer").click()
        page.get_by_text(text).wait_for(state="detached")
        assert row(path, raised[0]["id"])["answer"] == {text: "Chrome, Firefox"}
    finally:
        close_page(page)


@pytest.mark.parametrize("payload", [{"questions": QUESTIONS[:1]}, {"question": "Which database?"}], ids=["list", "single"])
def test_an_answered_card_stays_disabled_until_the_list_has_reloaded(browser, serve, payload):
    base_url, path, raised = serve(raises=[payload])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        loaded(page)
        card = page.locator("article.pass").first
        card.get_by_role("textbox").fill("SQLite")
        held, sent = [], []
        page.route(LIST_URL, lambda route: held.append(route))  # the reload after the answer never arrives
        page.on("request", lambda r: sent.append(r.url) if DECIDE_URL.search(r.url) else None)
        button = card.get_by_role("button", name="Answer")
        with page.expect_response(DECIDE_URL):
            button.click()
        until(lambda: held, "the reload is on its way", pump=pump(page))
        assert button.is_disabled() and card.get_by_role("button", name="Reject").is_disabled()
        button.click(force=True)
        assert len(sent) == 1
        assert row(path, raised[0]["id"])["status"] == "answered"
    finally:
        close_page(page)


@pytest.mark.parametrize("payload,text", [
    ({"question": "Which database?"}, "The agent gets your note."),
    ({"question": "Which database?", "suggested_answer": "SQLite"},
     "The agent gets your note and goes on with its suggested answer."),
], ids=["no suggestion", "suggestion"])
def test_rejecting_one_question_promises_the_suggested_answer_only_when_there_is_one(browser, serve, payload, text):
    base_url, _, _ = serve(raises=[payload])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        loaded(page)
        page.locator("article.pass").first.get_by_role("button", name="Reject").click()
        dlg = page.get_by_role("dialog", name="Reject this question")
        assert dlg.locator("p").all_inner_texts() == [text]
    finally:
        close_page(page)


@pytest.mark.parametrize("gate,screen", [("stuck", "approvals"), ("question", "inbox")])
def test_a_decided_card_shows_a_dict_answer_as_one_line_per_question(browser, serve, gate, screen):
    base_url, path, _ = serve(raises=[])
    conn = db.connect(path)
    made = approvals.raise_gate(conn, EventBus(), DEMO_ID, gate, "Asked", payload={"questions": QUESTIONS}).approval
    approvals.decide(conn, EventBus(), DEMO_ID, made["id"], "answer", decider_kind="human", decider_id="human",
                     answer=ANSWERS)
    conn.close()
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/{screen}")
        card = page.locator("article.pass.done", has_text="Which port does it listen on?")
        if screen == "inbox":  # its decided cards are folded away
            page.locator("summary", has_text="Decided").click()
        card.wait_for()
        text = card.inner_text()
        assert "Which database should we use?: SQLite\nWhich port does it listen on?: 9090" in text
        assert "{" not in text
    finally:
        close_page(page)
