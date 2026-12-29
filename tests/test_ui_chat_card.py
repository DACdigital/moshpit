"""The card of a proposed change in the Chat page and the PO inbox: what it shows and what its buttons send. The card
data and the decision are answered by the test (tests/test_chat_view.py covers the server's side), so no agent runs.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.flow import chat_card, lead_chat, plan
from tests.test_chat_change import PLAN, cut, new
from tests.test_ui_lead_chat import PHONE, WIDE, browser, put, server  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page, pump
from tests.waiting import until

CARD = {
    "id": "AP-31", "at": "2026-01-01T10:14:00Z", "decided_at": None, "state": "open", "reason": None, "tasks": [],
    "specs_wait": False, "title": "Export a list as CSV", "why": "Accountants copy the lists by hand.",
    "cost": "About 2 more tasks", "risk": "Low", "running": ["T-14"], "untouched": {"milestones": 1, "items": 6},
    "milestones": [{"id": "M2", "name": "Sharing", "lane": "next", "lines": [
        {"kind": "new", "item": None, "title": "Export as CSV", "note": "Excel opens it", "after": ["R-6"]},
        {"kind": "cut", "item": "R-9", "title": "Print a list", "note": "no work was started"}]}],
    "brief": [{"title": "Scope", "lines": [{"kind": "out", "text": "A list can be printed."}]}],
}
MESSAGES = "**/chat/messages"
DECIDE = f"**/v1/projects/{DEMO_ID}/approvals/AP-31/decide"
INBOX = f"**/v1/projects/{DEMO_ID}/inbox"


def message(cards: list[dict]) -> dict:
    return {"id": "m1", "who": "person", "text": "Add an export, drop the printing.", "at": "2026-01-01T10:12:00Z",
            "reply_to": None, "run_id": None, "state": "answered", "no_answer": False, "numbers": None, "cards": cards}


@pytest.fixture
def open_page(browser, server):
    """Opens a page whose card is `card`. `sent` gets what the page posts, in order."""
    pages = []

    def make(card: dict, path: str = "chat", viewport=WIDE, refuse_decide: int = 0, refuse_message=False, warning=None):
        page = browser.new_context(viewport=viewport).new_page()
        sent = []

        def messages(route):
            if route.request.method == "POST":
                sent.append(("message", json.loads(route.request.post_data)))
                if refuse_message:
                    return route.fulfill(status=500, json={"error": {"code": "BOOM", "message": "Not this time."}})
                return route.fulfill(status=201, json={"id": "m2"})
            route.fulfill(json={"items": [message([card])], "lead": True})

        def decide(route):
            sent.append(("decide", json.loads(route.request.post_data)))
            if sum(kind == "decide" for kind, _ in sent) <= refuse_decide:
                return route.fulfill(status=409, json={"error": {"code": "BOOM", "message": "Already decided."}})
            route.fulfill(json={"id": "AP-31"})

        def inbox(route):
            response = route.fetch()
            body = response.json()
            approval = {"id": "AP-31", "gate": "proposal", "title": "Change", "status": card["state"], "mode": "human",
                        "payload": {"chat": "m1"}, "created_at": card["at"], "escalated": 0, "configured_mode": "human"}
            body["proposals"] = [{**approval, "card": card, "decision_warning": warning},
                                 {**approval, "id": "AP-32", "status": "open", "payload": {"title": "Not a card"}}]
            route.fulfill(response=response, json=body)

        page.route(MESSAGES, messages)
        page.route(DECIDE, decide)
        page.route(INBOX, inbox)
        pages.append(page)
        page.goto(f"{server[0]}/#/p/{DEMO_ID}/{path}")
        page.get_by_role("article", name="Proposal: Export a list as CSV").wait_for()
        return page, sent

    yield make
    for page in pages:
        close_page(page)
        page.context.close()


def card_of(page):
    return page.get_by_role("article", name="Proposal: Export a list as CSV")


@pytest.mark.parametrize("path", ["chat", "inbox"])
def test_an_open_card_shows_the_change_and_accept_sends_the_decision(open_page, path):
    page, sent = open_page(CARD, path)
    text = card_of(page).inner_text()

    for words in ("About 2 more tasks. The lead's guess.", "AP-31", "Accountants copy the lists by hand.", "Sharing", "Export as CSV", "goes after R-6",
                  "Print a list", "no work was started", "A list can be printed.", "About 2 more tasks",
                  "Not touched: 1 milestone and 6 items. T-14 is being worked on and goes on."):
        assert words in text, words
    listed = "/inbox" if path == "inbox" else "/chat/messages"
    with page.expect_response(lambda r: r.url.endswith(listed)):  # the list is read again once the decision is made
        card_of(page).get_by_role("button", name="Accept").click()

    assert sent == [("decide", {"outcome": "approve"})]
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    # the list may still say open for a moment: the card takes no second decision
    assert card_of(page).get_by_role("button", name="Accept").is_disabled()


def test_reject_needs_a_reason_and_sends_it(open_page):
    page, sent = open_page(CARD)
    card_of(page).get_by_role("button", name="Reject").click()
    ok = page.get_by_role("dialog").get_by_role("button", name="Reject")
    assert ok.is_disabled()

    page.get_by_role("dialog").get_by_role("textbox").fill("Not now.")
    ok.click()

    until(lambda: sent, "nothing was sent", pump=pump(page))
    assert sent == [("decide", {"outcome": "reject", "note": "Not now."})]


def test_change_it_sends_the_words_as_a_message_and_then_closes_the_card(open_page):
    page, sent = open_page(CARD)
    card_of(page).get_by_role("button", name="Change it").click()
    assert page.get_by_role("dialog").get_by_role("button", name="Send").is_disabled()
    page.get_by_role("dialog").get_by_role("textbox").fill("Only for accountants.")
    page.get_by_role("dialog").get_by_role("button", name="Send").click()

    until(lambda: len(sent) == 2, "two calls", pump=pump(page))
    assert sent == [("message", {"text": 'About AP-31 "Export a list as CSV": Only for accountants.'}),
                    ("decide", {"outcome": "reject", "note": "You asked for a change."})]


def test_a_refused_decision_is_shown_on_the_card(open_page):
    page, _ = open_page(CARD, refuse_decide=1)
    card_of(page).get_by_role("button", name="Accept").click()

    card_of(page).get_by_text("Already decided.").wait_for()


def test_change_it_again_after_a_failed_decision_does_not_send_the_words_twice(open_page):
    page, sent = open_page(CARD, refuse_decide=1)
    card_of(page).get_by_role("button", name="Change it").click()
    page.get_by_role("dialog").get_by_role("textbox").fill("Only for accountants.")
    page.get_by_role("dialog").get_by_role("button", name="Send").click()
    card_of(page).get_by_text("Already decided.").wait_for()

    card_of(page).get_by_role("button", name="Change it").click()

    until(lambda: [kind for kind, _ in sent] == ["message", "decide", "decide"], "the second decision",
          pump=pump(page))


def test_a_changed_item_without_new_tasks_still_says_that_its_spec_waits(open_page):
    page, _ = open_page({**CARD, "state": "applied", "specs_wait": True, "decided_at": "2026-01-01T10:16:00Z"})

    card_of(page).get_by_text("Their specs wait for you.").wait_for()


def test_the_closed_card_can_be_tapped_on_a_phone_and_its_lines_do_not_touch(open_page):
    page, _ = open_page({**CARD, "state": "applied", "tasks": ["T-15"], "decided_at": "2026-01-01T10:16:00Z"},
                        viewport=PHONE)

    assert card_of(page).locator("summary").bounding_box()["height"] >= 44
    verdict = card_of(page).locator(".verdict").bounding_box()
    tasks = card_of(page).get_by_text("1 new task: T-15.").bounding_box()
    assert tasks["y"] - (verdict["y"] + verdict["height"]) >= 6


@pytest.mark.parametrize("over,words", [
    ({"state": "accepted"}, "Waits for the planner"),
    ({"state": "planning"}, "The planner is writing it into the plan"),
    ({"state": "applied", "tasks": ["T-15", "T-16"], "specs_wait": True}, "2 new tasks: T-15, T-16. Their specs wait"),
    ({"state": "not_applied", "reason": "the planner added 0 of 1 item(s) to M2"}, "added 0 of 1"),
    ({"state": "rejected", "reason": "Not now."}, "Not now."),
    ({"state": "withdrawn"}, "Withdrawn"),
], ids=lambda v: v["state"] if isinstance(v, dict) else "")
def test_a_decided_card_is_closed_and_says_where_it_stands(open_page, over, words):
    page, _ = open_page({**CARD, "decided_at": "2026-01-01T10:16:00Z", **over})
    card = card_of(page)

    until(lambda: words.lower() in card.inner_text().lower(), words, pump=pump(page))
    assert card.get_by_role("button", name="Accept").count() == 0
    assert not card.get_by_text("Export as CSV").is_visible()
    card.get_by_text("What changed: 1 new, 1 cut, the brief").click()
    card.get_by_text("Export as CSV").wait_for()


@pytest.mark.parametrize("over,path", [({"state": "applied"}, "inbox"), ({"state": "not_applied"}, "inbox")])
def test_the_inbox_card_shows_the_warning_of_the_decision(open_page, over, path):
    page, _ = open_page({**CARD, "decided_at": "2026-01-01T10:16:00Z", **over}, path,
                        warning="The note of this decision was not saved.")

    card_of(page).locator("xpath=..").get_by_role("alert").filter(has_text="was not saved").wait_for()


@pytest.mark.parametrize("button,ok", [("Change it", "Send"), ("Reject", "Reject")])
def test_the_typed_words_stay_when_they_cannot_be_sent(open_page, button, ok):
    page, sent = open_page(CARD, refuse_message=True, refuse_decide=1)
    card_of(page).get_by_role("button", name=button).click()
    page.get_by_role("dialog").get_by_role("textbox").fill("Only for accountants.")
    page.get_by_role("dialog").get_by_role("button", name=ok).click()
    card_of(page).get_by_text("Not this time.").or_(card_of(page).get_by_text("Already decided.")).wait_for()

    card_of(page).get_by_role("button", name=button).click()

    assert page.get_by_role("dialog").get_by_role("textbox").input_value() == "Only for accountants."


@pytest.mark.parametrize("over,words", [
    ({"state": "expired"}, ["Expired"]),
    ({"state": "not_applied"}, ["Accepted by you", "Not applied in full"]),
    ({"state": "applied"}, ["In the plan"]),
    ({"state": "applied", "milestones": []}, ["In the brief"]),
], ids=["expired", "not applied", "plan", "brief only"])
def test_a_decided_card_names_its_end(open_page, over, words):
    page, _ = open_page({**CARD, "decided_at": "2026-01-01T10:16:00Z", **over})

    for w in words:
        until(lambda: w.lower() in card_of(page).inner_text().lower(), w, pump=pump(page))


def test_each_milestone_says_its_lane_and_every_kind_of_line_is_named(open_page):
    line = {"item": "R-1", "note": "why", "after": []}
    road = [{"id": f"M{n}", "name": name, "lane": lane, "lines": [{**line, "kind": kind, "title": kind}]}
            for n, (name, lane, kind) in enumerate([("Core", "now", "changed"), ("Sharing", "next", "moved"),
                                                    ("Extras", "later", "new")], 1)]
    page, _ = open_page({**CARD, "milestones": road, "running": ["T-1", "T-2"]})
    card = card_of(page)

    assert [" ".join(t.lower().split()) for t in card.locator(".c-m").all_inner_texts()] == [
        "now m1 core", "next m2 sharing", "later m3 extras"]
    assert [t.lower() for t in card.locator(".c-l .rl").all_inner_texts()][:3] == ["changed", "moved", "new"]
    assert "T-1, T-2 are being worked on and go on." in card.inner_text()


def test_the_chat_link_counts_open_cards(open_page):
    page, _ = open_page(CARD)

    page.get_by_role("link", name="Chat 1 open proposals").first.wait_for()


def test_the_card_fits_a_phone(open_page):
    page, _ = open_page(CARD, viewport=PHONE)

    wider = page.evaluate("""() => [...document.querySelectorAll('.rcard, .rcard *')]
        .filter(e => { const r = e.getBoundingClientRect(); return r.width && (r.right > innerWidth || r.left < 0) })
        .map(e => e.className)""")
    assert wider == []


@pytest.mark.parametrize("path", ["chat", "inbox"])
def test_the_page_draws_the_card_the_server_sends(browser, server, path):
    """Nothing is answered by the test: the card is made by moshpit and read by the page. No button is pressed, as a
    decision would start an agent."""
    base, app = server
    conn = db.connect(app.state.db_path)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (DEMO_ID,))
    project = dict(conn.execute("SELECT id, repo_path FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
    for table in ("task", "spec", "roadmap_item", "milestone"):  # a roadmap with ids the card can name
        conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (DEMO_ID,))
    conn.commit()
    plan.write_plan(conn, None, project, PLAN, agent_id=None)
    message = lead_chat.send(conn, DEMO_ID, "Add an export.", "t")["id"]
    conn.commit()
    chat_card.propose(conn, EventBus(), project, agent_id="A-01", run_id=None, message_id=message,
                      title="Export a list as CSV", why="You asked.", cost="Small", risk="Low",
                      changes=[new(), cut("R-9")], brief={})
    conn.commit()
    conn.close()
    page = browser.new_context(viewport=WIDE).new_page()
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/{path}")
        card = page.get_by_role("article", name="Proposal: Export a list as CSV")
        card.get_by_text("Export as CSV").wait_for()
        for words in ("Sharing", "Extras", "Print", "no work was started", "Small. The lead's guess."):
            assert words in card.inner_text(), words
        assert card.get_by_role("button", name="Accept").is_enabled()
    finally:
        close_page(page)
        page.context.close()
