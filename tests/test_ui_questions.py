"""The Open questions screen in a real browser: a batch of agent questions, answered one at a time, and what the
screen does in every state it can be in (reject, stale list, double submit, hostile text, no number, empty).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
import re
import shutil
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals, questions
from tests import ui_server
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
BATCH = [
    {"question": "Which database should we use?", "why": "It decides the schema.", "suggested_answer": "SQLite",
     "options": ["SQLite", "Postgres"]},
    {"question": "Which port does it listen on?", "why": "Firewall rules need it.", "suggested_answer": "8080"},
    {"question": "What is the product called?", "why": "It goes in the title bar.", "suggested_answer": "Moshpit"},
]
HOSTILE = "<img src=x onerror=alert(1)>\nline2\x07bell"
LIST_URL = re.compile(r"/approvals\?")
DECIDE_URL = re.compile(r"/approvals/[^/]+/decide$")


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """serve(batch, plain=()) -> (base_url, db path, the numbered approvals). Every call is a new app and database."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    servers: list = []
    stack = contextlib.ExitStack()

    def make(batch, plain=(), role="backend-dev"):
        tmp = tmp_path / f"s{len(servers)}"
        path = tmp / "m.db"
        seed_demo(path, tmp / "repo")
        conn = db.connect(path)
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")  # leave only our questions
        conn.commit()
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = ? LIMIT 1",
                             (DEMO_ID, role)).fetchone()["id"]
        made = []
        if batch:
            made = questions.raise_batch(conn, EventBus(), DEMO_ID, questions.check_batch(batch), role=role,
                                         agent_id=agent, run_id=None, task_id=None)
        for text in plain:  # an older question: no number, no why
            made.append(approvals.raise_gate(conn, EventBus(), DEMO_ID, "stuck", f"Question: {text}", role=role,
                                             agent_id=agent, payload={"question": text}).approval)
        conn.close()
        servers.append(stack.enter_context(ui_server.serve(create_app(path, ui_dist=DIST))))
        return servers[-1], path, made

    yield make
    stack.close()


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


def label(card):
    return card.get_attribute("aria-label").split(":")[0]


def row(path, aid):
    conn = db.connect(path)
    try:
        return approvals.get(conn, DEMO_ID, aid)
    finally:
        conn.close()


def decide_elsewhere(path, aid, outcome="answer", **kw):
    """Another tab or the API decides the question while this page still shows it."""
    conn = db.connect(path)
    try:
        approvals.decide(conn, EventBus(), DEMO_ID, aid, outcome, decider_kind="human", decider_id="other", **kw)
    finally:
        conn.close()


def freeze_list(page):
    """Keep serving the list the page has until its next decision call: a page that missed the change."""
    state = {"stale": False, "body": None}

    def on_list(route):
        if state["stale"] and state["body"] is not None:
            route.fulfill(status=200, headers={"content-type": "application/json"}, body=state["body"])
            return
        resp = route.fetch()
        state["body"] = resp.body()
        route.fulfill(response=resp)

    page.route(LIST_URL, on_list)
    page.on("request", lambda r: state.update(stale=False) if DECIDE_URL.search(r.url) else None)
    return state


# ---- one row per state; each gets a page on the Open questions screen and the approvals ----

def s_answer_one(page, path, made):
    cards = page.locator("article.pass")
    assert [label(c) for c in cards.all()] == ["Q-1", "Q-2", "Q-3"]
    first = cards.nth(0).inner_text()
    assert "Which database should we use?" in first and "Why it matters: It decides the schema." in first
    assert "Suggested answer: SQLite" in first
    boxes = page.get_by_role("textbox")
    assert boxes.count() == 3 and all(boxes.nth(i).input_value() == "" for i in range(3))
    second = cards.nth(1)
    second.get_by_role("button", name="Use suggested").click()
    assert second.get_by_role("textbox").input_value() == "8080"
    second.get_by_role("button", name="Answer").click()
    page.get_by_text("Which port does it listen on?").wait_for(state="detached")
    assert [label(c) for c in cards.all()] == ["Q-1", "Q-3"]
    got = row(path, made[1]["id"])
    assert got["status"] == "answered" and got["answer"] == "8080"
    page.goto(page.url.split("#")[0] + f"#/p/{DEMO_ID}")
    page.get_by_text("Answer 2 backend-dev questions").wait_for()


def s_reject(page, path, made):
    card = page.locator("article.pass").nth(0)
    card.get_by_role("button", name="Reject").click()
    page.get_by_role("dialog", name="Reject this question").get_by_label("Note").fill("Not needed now")
    page.get_by_role("dialog", name="Reject this question").get_by_role("button", name="Reject").click()
    page.get_by_text("Which database should we use?").wait_for(state="detached")
    assert page.locator("article.pass").count() == 2
    got = row(path, made[0]["id"])
    assert got["status"] == "rejected" and got["decision_note"] == "Not needed now"


def s_second_answer_refused(page, path, made):
    state = freeze_list(page)
    page.reload()
    loaded(page)
    state["stale"] = True  # from here the page keeps the list it has
    decide_elsewhere(path, made[0]["id"], answer="first answer")
    card = page.locator("article.pass").nth(0)
    card.get_by_role("textbox").fill("second answer")
    card.get_by_role("button", name="Answer").click()
    alert = page.get_by_role("alert")
    alert.filter(has_text="The list is refreshed.").wait_for()  # said once the reload is in
    assert "is answered, not open" in alert.inner_text() and "refreshed" in alert.inner_text()
    page.get_by_text("Which database should we use?").wait_for(state="detached")
    assert [label(c) for c in page.locator("article.pass").all()] == ["Q-2", "Q-3"]
    assert row(path, made[0]["id"])["answer"] == "first answer"


def s_stale_reject(page, path, made):
    state = freeze_list(page)
    page.reload()
    loaded(page)
    state["stale"] = True  # from here the page keeps the list it has
    decide_elsewhere(path, made[2]["id"], answer="done elsewhere")
    card = page.locator("article.pass").nth(2)
    card.get_by_role("button", name="Reject").click()
    page.get_by_role("dialog", name="Reject this question").get_by_label("Note").fill("late no")
    page.get_by_role("dialog", name="Reject this question").get_by_role("button", name="Reject").click()
    alert = page.get_by_role("alert")
    alert.wait_for()
    assert "is answered, not open" in alert.inner_text()
    page.get_by_text("What is the product called?").wait_for(state="detached")
    assert row(path, made[2]["id"])["status"] == "answered"


def s_double_submit(page, path, made):
    held, sent = [], []
    page.route(DECIDE_URL, lambda route: held.append(route))
    page.on("request", lambda r: sent.append(r.url) if DECIDE_URL.search(r.url) else None)
    card = page.locator("article.pass").nth(0)
    card.get_by_role("textbox").fill("SQLite")
    button = card.get_by_role("button", name="Answer")
    button.click()
    until(lambda: held, "the answer request is on its way", pump=pump(page))
    assert button.is_disabled() and card.get_by_role("button", name="Reject").is_disabled()
    button.click(force=True)  # a second click on a disabled button sends nothing
    held[0].continue_()
    page.get_by_text("Which database should we use?").wait_for(state="detached")
    assert len(sent) == 1
    assert row(path, made[0]["id"])["answer"] == "SQLite"


def s_error_ends_with_a_period(page, path, made):
    page.route(DECIDE_URL, lambda route: route.fulfill(
        status=409, headers={"content-type": "application/json"},
        body='{"error": {"code": "ALREADY_DECIDED", "message": "Already decided."}}'))
    card = page.locator("article.pass").nth(0)
    card.get_by_role("textbox").fill("SQLite")
    card.get_by_role("button", name="Answer").click()
    alert = page.get_by_role("alert")
    alert.filter(has_text="The list is refreshed.").wait_for()  # said once the reload is in
    assert alert.inner_text().strip().endswith("Already decided. The list is refreshed.")
    assert ".." not in alert.inner_text()


def s_plain_text(page, path, made):
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    card = page.locator("article.pass").nth(0)
    assert card.locator("img").count() == 0 and page.locator("main img").count() == 0
    text = card.text_content()
    assert "<img src=x onerror=alert(1)>" in text and "line2" in text and "\x07bell" in text
    assert dialogs == []


def s_unnumbered(page, path, made):
    cards = page.locator("article.pass")
    assert cards.count() == 1 and label(cards.first) == "Question"
    assert "Old style question?" in cards.first.inner_text()
    cards.first.get_by_role("textbox").fill("Yes")
    cards.first.get_by_role("button", name="Answer").click()
    page.get_by_text("Old style question?").wait_for(state="detached")
    assert row(path, made[0]["id"])["answer"] == "Yes"


def s_empty(page, path, made):
    page.get_by_text("No open questions").wait_for()
    assert page.locator("article.pass").count() == 0


def s_reason(page, path, made):
    cards = page.locator("article.pass")
    legal, plain = cards.nth(0).inner_text(), cards.nth(1).inner_text()
    assert "Needs you because: it is a legal matter: only the owner may decide it" in legal
    assert "Needs you because: the agent did not say what kind of question this is" in plain


def crew_decides(path, agent_id):
    """The lead answers one how question of an autonomous project. Returns the question the crew decided."""
    conn = db.connect(path)
    try:
        conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = ?", (DEMO_ID,))
        conn.commit()  # raise_batch takes the write lock itself (BEGIN IMMEDIATE): no transaction may be open before it
        lead = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = "
                            "(SELECT lead_role FROM project WHERE id = ?) LIMIT 1", (DEMO_ID, DEMO_ID)).fetchone()["id"]
        crew = questions.raise_batch(
            conn, EventBus(), DEMO_ID,
            questions.check_batch([{"question": "Which test runner?", "why": "CI needs it.",
                                    "suggested_answer": "pytest", "kind": "how"}]),
            role="backend-dev", agent_id=agent_id, run_id=None, task_id=None)[0]
        assert crew["mode"] == "lead"
        approvals.decide(conn, EventBus(), DEMO_ID, crew["id"], "answer", decider_kind="lead", decider_id=lead,
                         note="the plan says pytest", answer="pytest")
        return crew
    finally:
        conn.close()


def s_crew_count(page, path, made):
    page.get_by_text("0 answered by the crew").wait_for()
    crew_decides(path, made[0]["agent_id"])
    page.reload()
    page.get_by_text("1 answered by the crew").wait_for()
    assert page.locator("article.pass").count() == 3  # the crew's answer is not on the list


ONE = [{**BATCH[0], "question": HOSTILE}]
REASONS = [{**BATCH[0], "kind": "legal"}, BATCH[1]]
STATES = [  # id, batch, older questions without a number, what to do
    ("crew_answered_count", BATCH, (), s_crew_count),
    ("reason_for_the_human", REASONS, (), s_reason),
    ("answer_one", BATCH, (), s_answer_one),
    ("reject", BATCH, (), s_reject),
    ("second_answer_refused", BATCH, (), s_second_answer_refused),
    ("stale_list_reject", BATCH, (), s_stale_reject),
    ("double_submit", BATCH, (), s_double_submit),
    ("error_ends_with_a_period", BATCH, (), s_error_ends_with_a_period),
    ("plain_text", ONE, (), s_plain_text),
    ("unnumbered", [], ("Old style question?",), s_unnumbered),
    ("empty", [], (), s_empty),
]


@pytest.mark.parametrize("batch,plain,run", [s[1:] for s in STATES], ids=[s[0] for s in STATES])
def test_the_open_questions_screen_in_every_state(browser, serve, batch, plain, run):
    base_url, path, made = serve(batch, plain)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        if made:
            loaded(page)
        run(page, path, made)
    finally:
        close_page(page)


def test_your_move_points_to_the_list(browser, serve):
    base_url, _, _ = serve(BATCH)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_text("Answer 3 backend-dev questions").wait_for()
        page.get_by_role("button", name="Answer").first.click()
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("batch,plain,line", [
    (BATCH, (), "The crew goes on with its suggested answers. An answer you give later is kept as a decision and "
                "changes no finished work by itself."),
    ((), ("Old style question?",), "The crew is waiting for your answer."),
], ids=["goes_on", "waits"])
def test_your_move_says_whether_the_crew_waits(browser, serve, width, batch, plain, line):
    base_url, _, _ = serve(batch, plain)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_role("region", name="Your move").get_by_text(line, exact=True).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        page.close()


def test_project_home_links_to_the_list_and_has_no_answer_box_or_count_for_questions(browser, serve):
    base_url, _, _ = serve(BATCH, ("Old style question?",))
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_text("4 agent questions wait for your answer in Open questions").wait_for()
        assert page.get_by_role("heading", name="Backstage passes waiting 0").count() == 1
        assert page.get_by_text("No passes waiting").count() == 0
        assert page.get_by_label(re.compile("Your answer")).count() == 0 and page.locator("article.pass").count() == 0
    finally:
        page.close()


def test_approvals_and_discovery_link_to_the_list_and_have_no_second_answer_box(browser, serve):
    base_url, _, _ = serve(BATCH, ("Old style question?",), role="analyst")  # Discovery shows analyst questions
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        page.get_by_text("4 agent questions wait for your answer in Open questions").wait_for()
        assert page.get_by_role("textbox").count() == 0 and page.get_by_text("No passes waiting").count() == 0
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text("4 questions wait in Open questions").wait_for()  # numbered or not: one link line
        assert page.get_by_role("textbox", name="Your answer").count() == 0
        page.get_by_text("4 questions wait in Open questions").click()
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
    finally:
        page.close()


def test_the_crew_answer_setup_of_the_count_screen_test_runs_without_a_browser(tmp_path):
    """The setup of the crew_answered_count state, run on its own: it skips locally with the browser, so the
    setup is checked here (a write before raise_batch once left a transaction open and raise_batch failed)."""
    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    try:
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'backend-dev' LIMIT 1",
                             (DEMO_ID,)).fetchone()["id"]
        assert approvals.crew_answered(conn, DEMO_ID) == 0
        crew_decides(path, agent)
        assert approvals.crew_answered(conn, DEMO_ID) == 1
    finally:
        conn.close()
