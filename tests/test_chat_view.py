"""What the pages show of a card of the chat: where it hangs, what is on it and where it stands."""

import threading

import pytest

from moshpit.flow import chat_view, lead_chat
from moshpit.gates import approvals
from moshpit.integrations.config import data_dir_of
from tests.test_chat_apply import EXPORT, Planner, added, outcome, task_of
from tests.test_chat_card import api, conn, mid, put  # noqa: F401  (fixtures)
from tests.test_chat_change import _item, changed, cut, new


def messages(api) -> list[dict]:
    return api.ok(api.get("/chat/messages"))["items"]


def shown(api) -> dict:
    """The one card of the chat."""
    [card] = [c for m in messages(api) for c in m.get("cards", [])]
    return card


def settle(api, conn, a: dict, decision: str = "approve") -> None:
    api.ok(api.decide(a["id"], decision, note="Not now." if decision == "reject" else None))
    if decision == "approve":
        api.until(lambda: outcome(conn, a["id"]), "the card was not finished")


def test_a_card_hangs_under_the_message_until_it_is_answered_then_under_the_answer(api, conn, put, mid):
    a = put()

    [asked] = messages(api)
    assert asked["id"] == mid and [c["id"] for c in asked["cards"]] == [a["id"]]

    lead_chat.answer(conn, data_dir_of(conn), "demo", mid, "Here is a card.")
    conn.commit()

    asked, answer = messages(api)
    assert asked["cards"] == [] and [c["id"] for c in answer["cards"]] == [a["id"]]


def test_an_open_card_carries_what_the_page_draws(api, conn, put):
    put(cut("R-9"), new(), brief={"scope": "Lists can be exported."})

    card = shown(api)

    assert card["state"] == "open" and card["title"] == "Add an export" and card["why"] == "You asked for it."
    assert (card["cost"], card["risk"]) == ("About 4 h", "None known")
    assert [(m["id"], m["lane"]) for m in card["milestones"]] == [("M2", "next"), ("M3", "later")]
    assert [b["title"] for b in card["brief"]] == ["Scope"]
    assert "text" not in card["brief"][0] and {"kind": "new", "text": "Lists can be exported."} in card["brief"][0]["lines"]
    assert card["untouched"] == {"milestones": 1, "items": 5} and card["reason"] is None and card["tasks"] == []


def test_a_rejected_card_says_so(api, conn, put):
    a = put()

    settle(api, conn, a, "reject")

    card = shown(api)
    assert card["state"] == "rejected" and card["reason"] == "Not now." and card["decided_at"]


def test_an_accepted_card_is_planning_while_the_planner_writes_then_applied_with_its_new_tasks(api, conn, put):
    release = threading.Event()
    Planner(api, added(EXPORT), release=release)
    a = put(new())

    api.ok(api.decide(a["id"]))
    api.until(lambda: shown(api)["state"] == "planning", "the planner did not start")
    release.set()
    api.until(lambda: outcome(conn, a["id"]), "the card was not finished")

    card = shown(api)
    assert card["state"] == "applied" and card["tasks"] == [task_of(conn, "R-20")]
    waiting = conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = 'demo' AND gate = 'spec' AND status = 'open'"
                           " AND json_extract(payload, '$.item_id') = 'R-20'").fetchone()[0]
    assert card["specs_wait"] is bool(waiting)


def test_an_accepted_card_waits_while_its_planner_cannot_start(api, conn, put):
    Planner(api, added(EXPORT))
    a = put(new())
    api.ok(api.post("/build/dispatcher/pause", {"reason": "a break"}), 200)

    api.ok(api.decide(a["id"]))
    api.until(lambda: conn.execute("SELECT 1 FROM held_step WHERE step = 'apply_cards'").fetchone())

    assert shown(api)["state"] == "accepted"


def test_a_task_that_someone_else_adds_while_the_planner_writes_is_not_the_cards(api, conn, put):
    release = threading.Event()
    Planner(api, added(EXPORT), release=release)
    a = put(new())
    api.ok(api.decide(a["id"]))
    api.until(lambda: shown(api)["state"] == "planning", "the planner did not start")

    other = api.ok(api.post("/tasks", {"title": "Tidy up", "owns": ["tidy.py"]}), 201)["id"]
    release.set()
    api.until(lambda: outcome(conn, a["id"]), "the card was not finished")

    assert shown(api)["tasks"] == [task_of(conn, "R-20")] != [other]


@pytest.mark.parametrize("gate,item,status,waits", [
    ("spec", "R-20", "open", True),
    ("spec", "R-20", "approved", False),
    ("spec", "R-6", "open", False),
    ("dependency", "R-20", "open", False),
], ids=["open spec of the card", "decided spec", "spec of another item", "another gate"])
def test_only_an_open_spec_of_what_the_card_did_waits(api, conn, put, gate, item, status, waits):
    Planner(api, added(EXPORT))
    a = put(new())
    settle(api, conn, a)
    conn.execute("UPDATE approval SET status = 'approved' WHERE project_id = 'demo' AND gate = 'spec'")
    other = approvals.raise_gate(conn, api.c.app.state.flow.bus, "demo", "spec", "Spec", payload={"item_id": item})
    conn.execute("UPDATE approval SET gate = ?, status = ? WHERE project_id = 'demo' AND id = ?",
                 (gate, status, other.approval["id"]))
    conn.commit()

    assert shown(api)["specs_wait"] is waits


def test_a_card_that_only_changes_an_item_says_that_its_spec_waits(api, conn, put):
    rewritten = {**_item("R-7", "Sign-in link", "Send", "Open"), "spec": "1. It is safe.\n2. It opens."}
    planner = Planner(api, added(rewritten))
    a = put(changed("R-7"))

    settle(api, conn, a)

    card = shown(api)
    assert (card["state"], planner.refused) == ("applied", [])
    assert [g for g in api.ok(api.get("/approvals?status=open"))["items"]
            if g["gate"] == "spec" and g["payload"]["item_id"] == "R-7"], "no spec gate to wait for"
    assert card["specs_wait"] is True


def test_an_open_card_does_not_speak_of_a_spec_that_waits_already(api, conn, put):
    approvals.raise_gate(conn, api.c.app.state.flow.bus, "demo", "spec", "Spec of R-7", payload={"item_id": "R-7"})
    conn.commit()
    put(changed("R-7"))

    assert shown(api)["specs_wait"] is False


def test_a_card_that_could_not_be_applied_says_why(api, conn, put):
    Planner(api, None)
    a = put(new())

    settle(api, conn, a)

    card = shown(api)
    assert card["state"] == "not_applied" and "added 0 of 1" in card["reason"] and card["tasks"] == []


def test_the_inbox_shows_the_same_card(api, conn, put):
    a = put()

    [proposal] = [p for p in api.ok(api.get("/inbox"))["proposals"] if p["id"] == a["id"]]

    assert proposal["card"] == shown(api)


def test_a_message_without_a_card_has_none(api, conn, mid):
    assert [m["cards"] for m in messages(api)] == [[]]


def test_a_proposal_of_the_advisor_is_not_a_card(api, conn, mid):
    a = approvals.raise_gate(conn, api.c.app.state.flow.bus, "demo", "proposal", "Drop the printing",
                             agent_id="A-01", payload={"kind": "cut", "title": "Drop the printing"}).approval
    conn.commit()

    assert [m["cards"] for m in messages(api)] == [[]]
    [proposal] = [p for p in api.ok(api.get("/inbox"))["proposals"] if p["id"] == a["id"]]
    assert "card" not in proposal


def test_a_card_whose_message_is_not_shown_is_left_out(conn, put):
    put()

    assert chat_view.put_on(conn, "demo", []) == []


@pytest.mark.parametrize("kind", ["brief only", "planned", "failed"])
def test_the_pages_are_told_when_a_card_is_finished(api, conn, put, kind):
    Planner(api, added(EXPORT) if kind == "planned" else None)
    if kind == "brief only":
        a = put(changes_override=[], brief={"scope": "Lists can be exported."})
    else:
        a = put(new())

    async def listen():  # the queue belongs to the loop that publishes to it
        return api.c.app.state.flow.bus.subscribe()
    events = api.c.portal.call(listen)

    settle(api, conn, a)

    seen = []

    def told():
        while not events.empty():
            seen.append(events.get_nowait())
        return any(e.get("kind") == "chat" for e in seen)

    api.until(told, "no chat event")
