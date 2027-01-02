"""The plain question fields in the question cards in a real browser: the version a person can read on the PO inbox
and on the Open questions list, the agent's own text behind one closed line, a card that fits a phone, and a decided
card that shows the answer instead of the lead's recommendation.

Those two cards are tested, and the pass card of a question the person answered. A PO question (gate `question`) is
drawn nowhere else: the home and approvals screens ask for the list with `inbox=false`, which leaves gate `question`
and `proposal` out (ui/src/api.ts waitingApprovals, ui/src/screens/Approvals.tsx, gates/approvals.py list_approvals).
An open question with plain fields is the person's by then (approvals.escalate sets mode `human`), and the approvals
screen shows such a question as a note that links to Open questions, so Pass.tsx draws a plain question only once a
person answered it: that card is the last test below. Row 20 of the brief (the home card of a PO question) is
unreachable for the first reason; it is reported to the lead. Pass.tsx is wired with the same component.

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
from tests.test_approvals import LEAD
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
AGENT_Q = "Acceptance tests R-2 and R-4 assert the exact old usage line, but R-7 requires `search WORD`."
PLAIN_Q = "May we change the app's help text? It should now also list the new search command."
WHY = "About 20 older tests check the old text word for word, so they must change too."
CONTEXT = "The help of the app was written for the old search command only."
REC = "Yes, list search in the help"
OPTS = [REC, "No, leave the help as it is"]
EFFECTS = ["The crew changes that one line in the tests.", "Search works, but the help does not mention it."]
PLAIN = {"question": PLAIN_Q, "why": WHY, "options": OPTS, "option_effects": EFFECTS, "recommendation": REC}
HOSTILE = "<b>bold</b> " + "long" * 20 + "\n**markdown**\n<img src=x onerror=alert(1)>"
HOSTILE_OPT = "A very long option " + "long" * 15
SUMMARY = "What the agent wrote"
Q_CARD = 'article[aria-label^="Question:"]'
MARK = re.compile(r"\(recommended\)")


def payload(plain=None, **extra):
    """The payload of a question as the tools store it: the agent's own question, its context and its recommendation,
    plus the plain fields when a person's version exists."""
    p = {"question": AGENT_Q, "context": CONTEXT, "options": OPTS, "recommendation": REC, "kind": "how", **extra}
    if plain is not None:
        p["plain"] = plain
    return p


@pytest.fixture
def serve(tmp_path):
    """make(cards, autonomy=None, decide=None) -> (base_url, db path, the raised approvals). cards is a list of (gate,
    payload), or ("batch", items) for a question batch. Every call is a new app and database. `autonomy` is set before
    the cards are raised, so it decides who they are raised for; `decide(conn, made)` decides them on the open
    connection, before the app starts: the demo's lead is gone by then, and a gone lead gives its questions to the
    person (lead.escalate_run_ended)."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    servers: list = []
    stack = contextlib.ExitStack()

    def make(cards, autonomy=None, decide=None):
        tmp = tmp_path / f"s{len(servers)}"
        path = tmp / "m.db"
        seed_demo(path, tmp / "repo")
        conn = db.connect(path)
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")  # leave only our cards
        if autonomy:  # an autonomous project raises a question of kind `how` for an agent seat, not for a person
            conn.execute("UPDATE project SET autonomy = ? WHERE id = ?", (autonomy, DEMO_ID))
        conn.commit()
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'backend-dev' LIMIT 1",
                             (DEMO_ID,)).fetchone()["id"]
        made = []
        for gate, spec in cards:
            if gate == "batch":
                made += questions.raise_batch(conn, EventBus(), DEMO_ID, questions.check_batch(spec),
                                              role="backend-dev", agent_id=agent, run_id=None, task_id=None)
                continue
            title = f"PO: {spec.get('question', '')}" if gate == "question" else f"Question: {spec.get('question', '')}"
            made.append(approvals.raise_gate(conn, EventBus(), DEMO_ID, gate, title[:200], role="backend-dev",
                                             agent_id=agent, payload=spec).approval)
        if decide:
            decide(conn, made)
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


def url(base_url, screen):
    return f"{base_url}/#/p/{DEMO_ID}/{screen}"


def open_screen(page, screen):
    """The screen is on screen and its card has settled."""
    if screen == "questions":
        page.get_by_role("heading", name="Open questions", exact=True).wait_for()
        page.wait_for_function("performance.getEntriesByType('resource')"
                               ".filter(e => /\\/approvals\\?/.test(e.name)).length >= 2")
        page.locator("article.pass").first.wait_for()
    else:
        page.get_by_role("heading", name="PO inbox").wait_for()
        page.wait_for_function("performance.getEntriesByType('resource')"
                               ".filter(e => /\\/inbox$/.test(e.name)).length >= 4")
        page.locator(Q_CARD).first.wait_for()


def card_on(page, screen):
    """The card of this test: the first one on a list that holds only it."""
    return page.locator(Q_CARD if screen == "inbox" else "article.pass").first


def open_decided(page):
    """The inbox keeps the decided cards in a closed line: open it and wait for the card to be on screen."""
    page.get_by_role("heading", name="PO inbox").wait_for()
    decided = page.locator("details > summary").filter(has_text=re.compile(r"^Decided")).first
    decided.wait_for()
    decided.click()
    page.locator(Q_CARD).first.wait_for()


def fits(page):
    """Nothing of the card runs off the screen sideways."""
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def mark_of(card):
    """The one option marked as recommended."""
    buttons = card.locator("button", has_text=MARK)
    assert buttons.count() == 1
    return buttons.first.inner_text()


def lead_version(card):
    """The version written for a person: its question and why, every option with its effect and the recommended
    mark, and the agent's own text behind one closed line that opens on a click. Nothing of the agent's is outside
    that line: not its question, not its context, not its suggestion."""
    text = card.inner_text()
    assert PLAIN_Q in text and WHY in text and AGENT_Q not in text
    assert CONTEXT not in text and "Agent suggests" not in text and "Suggested answer" not in text
    for effect in EFFECTS:
        assert text.count(effect) == 1
    assert REC in mark_of(card)
    folded = card.locator("details")
    assert folded.count() == 1 and folded.first.locator("summary").inner_text().strip() == SUMMARY
    assert folded.first.get_attribute("open") is None
    folded.first.locator("summary").click()
    opened = card.inner_text()
    assert AGENT_Q in opened and CONTEXT in opened


def shown(page, card):
    """A question with no plain fields: the agent's question, its why, an effect under every option and the
    recommended mark, and nothing folded away."""
    text = card.inner_text()
    assert AGENT_Q in text and text.count(WHY) == 1
    for effect in EFFECTS:
        assert text.count(effect) == 1
    assert REC in mark_of(card)
    assert card.locator("details").count() == 0


def test_the_open_questions_card_shows_the_leads_version(serve, browser):
    """Row 19. The agent suggested a different option than the one written for the person: the mark is on the person's."""
    base_url, path, made = serve([("stuck", payload(recommendation=OPTS[1], plain=PLAIN))])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "questions"))
        open_screen(page, "questions")
        card = card_on(page, "questions")
        lead_version(card)
        assert card.get_attribute("aria-label").endswith(PLAIN_Q)
        fits(page)
    finally:
        close_page(page)


def test_the_inbox_card_shows_the_leads_version(serve, browser):
    """Row 18. The agent suggested a different option than the one written for the person: the mark is on the person's."""
    base_url, path, made = serve([("question", payload(recommendation=OPTS[1], plain=PLAIN))])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "inbox"))
        open_screen(page, "inbox")
        card = card_on(page, "inbox")
        lead_version(card)
        assert PLAIN_Q in card.get_attribute("aria-label") and AGENT_Q not in card.get_attribute("aria-label")
        card.get_by_role("button", name=OPTS[1]).click()  # a pick goes in the answer box, as today
        assert card.get_by_label("Your answer").input_value() == OPTS[1]
        fits(page)
    finally:
        close_page(page)


def test_a_direct_ask_shows_why_and_what_each_option_does(serve, browser):
    """Row 15: moshpit_ask with why and option_effects as top-level payload keys, no plain fields."""
    base_url, path, made = serve([("stuck", payload(why=WHY, option_effects=EFFECTS))])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "questions"))
        open_screen(page, "questions")
        shown(page, card_on(page, "questions"))
        fits(page)
    finally:
        close_page(page)


def test_a_direct_question_with_why_and_effects_shows_them(serve, browser):
    """Row 16: ask_po with why and option_effects, stored as top-level payload keys."""
    base_url, path, made = serve([("question", payload(why=WHY, option_effects=EFFECTS))])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "inbox"))
        open_screen(page, "inbox")
        shown(page, card_on(page, "inbox"))
        fits(page)
    finally:
        close_page(page)


def test_a_batch_item_carries_what_each_option_does_to_the_card(serve, browser):
    """Row 17, shown: an ask_batch item with option_effects reads like any other question."""
    base_url, path, made = serve([("batch", [{"question": AGENT_Q, "why": WHY, "suggested_answer": REC,
                                              "options": OPTS, "option_effects": EFFECTS, "kind": "how"}])])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "questions"))
        open_screen(page, "questions")
        shown(page, card_on(page, "questions"))
        fits(page)
    finally:
        close_page(page)


def test_a_question_without_the_new_fields_renders_as_today(serve, browser):
    """Row 13: both cards keep their old text and have no folded line."""
    base_url, path, made = serve([("stuck", payload()), ("question", payload())])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        for screen in ("questions", "inbox"):
            page.goto(url(base_url, screen))
            open_screen(page, screen)
            card = card_on(page, screen)
            assert AGENT_Q in card.inner_text()
            assert card.locator("details").count() == 0
            assert card.locator("p.qeff").count() == 0  # an option with no effect shows no empty line
        fits(page)
    finally:
        close_page(page)


@pytest.mark.parametrize("screen", ["questions", "inbox"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_leads_version_fits_a_phone_and_a_desktop(serve, browser, screen, width):
    """Row 22: the cards of rows 18 and 19 at both widths, nothing sideways."""
    gate = "question" if screen == "inbox" else "stuck"
    base_url, path, made = serve([(gate, payload(plain=PLAIN))])
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(url(base_url, screen))
        open_screen(page, screen)
        card = card_on(page, screen)
        text = card.inner_text()
        assert PLAIN_Q in text and WHY in text and AGENT_Q not in text
        for effect in EFFECTS:
            assert text.count(effect) == 1
        assert card.locator("details").count() == 1
        fits(page)
    finally:
        close_page(page)


def test_hostile_text_in_the_plain_fields_stays_plain_text(serve, browser):
    """Row 21: long words, markup and newlines are shown as text, they wrap and nothing runs off the screen."""
    hostile = {"question": HOSTILE, "why": HOSTILE, "options": [HOSTILE_OPT, "the other one"],
              "option_effects": [HOSTILE, "nothing happens"], "recommendation": HOSTILE_OPT}
    base_url, path, made = serve([("stuck", payload(plain=hostile))])
    page = browser.new_page(viewport={"width": 390, "height": 900})
    dialogs: list = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    try:
        page.goto(url(base_url, "questions"))
        open_screen(page, "questions")
        card = card_on(page, "questions")
        text = card.text_content()
        assert "<b>bold</b>" in text and "**markdown**" in text and "<img src=x onerror=alert(1)>" in text
        assert card.locator("img").count() == 0
        assert dialogs == []
        fits(page)
    finally:
        close_page(page)


def test_a_decided_card_shows_the_answer_and_not_the_leads_recommendation_as_why(serve, browser):
    """Row 23: the person answered; the lead's recommendation is not shown as the reason."""
    base_url, path, made = serve([("question", payload(plain=PLAIN))])
    conn = db.connect(path)
    try:
        approvals.decide(conn, EventBus(), DEMO_ID, made[0]["id"], "answer", decider_kind="human", decider_id="po",
                         note=REC, answer=OPTS[1])
    finally:
        conn.close()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "inbox"))
        open_decided(page)
        text = card_on(page, "inbox").inner_text()
        assert f"Answer: {OPTS[1]}" in text
        assert f"Why: {REC}" not in text
    finally:
        close_page(page)


def test_a_decided_pass_card_shows_the_answer_and_not_the_leads_recommendation(serve, browser):
    """Row 23 on the approvals screen: the pass card of a question a person answered carries the version written for
    them, keeps the agent's own words behind the one closed line, and shows the answer rather than the note written
    when the question was escalated."""
    base_url, path, made = serve([("stuck", payload(plain=PLAIN))])
    conn = db.connect(path)
    try:
        approvals.decide(conn, EventBus(), DEMO_ID, made[0]["id"], "answer", decider_kind="human", decider_id="po",
                         note=REC, answer=OPTS[1])
    finally:
        conn.close()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "approvals"))
        page.get_by_role("heading", name="Decided").wait_for()
        assert page.get_by_text(PLAIN_Q).count() >= 1, "the pass card does not carry the version written for a person"
        card = page.locator("article.pass").filter(has_text=PLAIN_Q).first
        text = card.inner_text()
        assert AGENT_Q not in text and WHY in text and "Agent suggests" not in text
        assert text.count(PLAIN_Q) == 1, "the version written for the person is shown twice: as the title and again under it"
        folded = card.locator("details")
        assert folded.count() == 1 and folded.first.locator("summary").inner_text().strip() == SUMMARY
        folded.first.locator("summary").click()
        assert AGENT_Q in card.inner_text()
        text = card.inner_text()
        assert f"Answer: {OPTS[1]}" in text and f"Why: {REC}" not in text
        fits(page)
    finally:
        close_page(page)


def seat_answered(serve, gate, reason):
    """A question an agent seat decided, not a person: it carries the seat's answer and the seat's reason."""

    def answer(conn, made):
        approvals.decide(conn, EventBus(), DEMO_ID, made[0]["id"], "answer", decider_kind="lead", decider_id=LEAD,
                         note=reason, answer=OPTS[1])

    return serve([(gate, payload(plain=PLAIN))], autonomy="autonomous", decide=answer)[0]


def test_a_decided_inbox_card_keeps_the_reason_of_an_agent_seat(serve, browser):
    """A question a seat answered, not a person: the reason the seat left stays beside the answer, which is shown
    alone only when a person decided."""
    reason = "Checked both options against the tests: only the help line changes."
    base_url = seat_answered(serve, "question", reason)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "inbox"))
        open_decided(page)
        text = card_on(page, "inbox").inner_text()
        assert f"Why: {reason}" in text, "the reason of a seat decision is gone from the decided card"
        assert f"Answer: {OPTS[1]}" in text
        assert ".." not in text, "the reason and the answer put two full stops between them"
        fits(page)
    finally:
        close_page(page)


def test_a_decided_pass_card_keeps_the_reason_of_an_agent_seat(serve, browser):
    """The same card on the approvals screen, where Pass.tsx draws it."""
    reason = "Checked both options against the tests: only the help line changes."
    base_url = seat_answered(serve, "stuck", reason)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "approvals"))
        page.get_by_role("heading", name="Decided").wait_for()
        card = page.locator("article.pass").filter(has_text=PLAIN_Q).first
        text = card.inner_text()
        assert f"Why: {reason}" in text, "the reason of a seat decision is gone from the decided card"
        assert f"Answer: {OPTS[1]}" in text
        assert ".." not in text, "the reason and the answer put two full stops between them"
        fits(page)
    finally:
        close_page(page)


def test_a_question_with_no_option_list_draws_no_empty_option_box(serve, browser):
    """A question the agent asked without an option list — and a run moshpit parked as stuck with its reason — leave
    the person typing the answer. No empty option box is drawn above that box on the PO inbox, on Open questions or
    on Home, where the same cards go through the pass card."""
    base_url, path, made = serve([("question", {"question": AGENT_Q}),
                                  ("stuck", {"question": AGENT_Q, "recommendation": REC}),
                                  ("stuck", {"reason": "the run gave up", "last_message": "I cannot go on"})])
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(url(base_url, "inbox"))
        open_screen(page, "inbox")
        card = card_on(page, "inbox")
        assert AGENT_Q in card.inner_text(), "the inbox card is not this question"
        assert card.locator("div.qopts").count() == 0, "an empty option box is drawn above the answer"
        assert card.get_by_label("Your answer").count() == 1, "the person cannot type an answer"
        page.goto(url(base_url, "questions"))
        open_screen(page, "questions")
        card = card_on(page, "questions")
        assert AGENT_Q in card.inner_text(), "the open questions card is not this question"
        assert card.locator("div.qopts").count() == 0, "an empty option box is drawn above the answer"
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_role("heading", name="Backstage passes waiting").wait_for()
        page.locator("article.pass").first.wait_for()
        assert page.locator("div.qopts").count() == 0, "an empty option box is drawn on a pass with no option list"
        fits(page)
    finally:
        close_page(page)
