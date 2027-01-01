"""A card of the chat: what the lead asks to change, kept as a proposal that only a person decides."""

from pathlib import Path

import pytest

from moshpit import db, stops
from moshpit.flow import chat_card, lead_chat, plan
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.integrations.config import data_dir_of
from tests.test_chat_change import PLAN, cut, moved, new

WHY = {"title": "Add an export", "why": "You asked for it.", "cost": "About 4 h", "risk": "None known"}


@pytest.fixture
def api(build_api):
    client, f = build_api()
    with client:
        yield f


@pytest.fixture
def conn(api, tmp_path):
    c = db.connect(tmp_path / "db" / "api.db")
    stops.stop(c, "demo", stops.LEAD)  # no lead runs here: the card is put by hand
    c.commit()
    project = dict(c.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone())
    plan.write_plan(c, None, project, PLAN, agent_id=None)
    c.commit()
    yield c
    c.close()


@pytest.fixture
def mid(conn):
    message = lead_chat.send(conn, "demo", "Please add an export.", "t")["id"]
    conn.commit()
    return message


@pytest.fixture
def put(api, conn, mid):
    def make(*changes, message_id=None, brief=None, changes_override=None, **over):
        project = dict(conn.execute("SELECT id, repo_path FROM project WHERE id = 'demo'").fetchone())
        try:
            return chat_card.propose(conn, api.c.app.state.flow.bus, project, agent_id="A-01", run_id=None,
                                     message_id=message_id or mid, brief=brief or {},
                                     changes=list(changes or [new()]) if changes_override is None else changes_override,
                                     **{**WHY, **over})
        except GateError:
            conn.rollback()  # as the closing of the caller's connection does
            raise
    return make


def refused(put, *changes, **kw) -> str:
    with pytest.raises(GateError) as e:
        put(*changes, **kw)
    return e.value.code


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_a_card_is_an_open_proposal_that_waits_for_a_person(conn, put, mid, autonomy):
    conn.execute("UPDATE project SET autonomy = ? WHERE id = 'demo'", (autonomy,))
    conn.commit()

    a = put(cut(), new())

    assert (a["gate"], a["status"], a["mode"]) == ("proposal", "open", "human")
    pl = a["payload"]
    assert pl["chat"] == mid and pl["title"] == "Add an export"
    assert [m["id"] for m in pl["card"]["milestones"]] == ["M2", "M3"]
    assert "R-9" in pl["changes"] and "Export as CSV" in pl["changes"]


def test_the_lead_cannot_decide_its_own_card(api, conn, put):
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    conn.commit()
    a = put()

    for outcome in ("approve", "reject"):
        with pytest.raises(GateError) as e:
            approvals.decide(conn, api.c.app.state.flow.bus, "demo", a["id"], outcome, decider_kind="lead",
                             decider_id="A-01", note="fine", inside_scope=True)
        assert e.value.code == "HUMAN_ONLY"


def test_a_card_answers_a_message_of_the_person_of_this_project(conn, put):
    said = lead_chat.add(conn, "demo", "lead", "I can do that.")
    conn.commit()

    assert refused(put, message_id=said["id"]) == "NOT_FOUND"
    assert refused(put, message_id="nothing") == "NOT_FOUND"


def test_one_message_has_one_open_card(put):
    put()

    assert refused(put, cut()) == "DUPLICATE_GATE"


def test_there_is_no_card_before_build(conn, put):
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = 'demo'")
    conn.commit()

    assert refused(put) == "WRONG_PHASE"


def test_the_texts_are_compared_before_the_database_is_locked(api, conn, put):
    other = db.connect(data_dir_of(conn) / "api.db")
    other.execute("BEGIN IMMEDIATE")
    conn.execute("PRAGMA busy_timeout = 0")  # to wait for the lock would fail at once
    try:
        assert refused(put, brief={"scope": "x\n" * 2001}, changes_override=[]) == "BAD_CHANGE"
    finally:
        other.close()


def test_the_texts_are_compared_once_and_not_under_the_lock(conn, put):
    locked: list[bool] = []

    class Brief(dict):
        def items(self):  # the comparison walks the sections
            locked.append(conn.in_transaction)
            return super().items()

    put(brief=Brief(scope="Lists can be exported."), changes_override=[])

    assert locked == [False]


def test_a_brief_that_is_not_a_table_of_texts_is_refused(put):
    assert refused(put, brief="all of it", changes_override=[]) == "BAD_CHANGE"


def test_a_move_is_not_on_a_card_yet(put):
    assert refused(put, moved()) == "BAD_CHANGE"


def test_a_card_is_checked_against_the_roadmap(put):
    assert refused(put, cut("R-99")) == "BAD_CHANGE"


@pytest.mark.parametrize("field", ["title", "why", "cost", "risk"])
def test_a_card_says_why_and_what_it_costs(put, field):
    assert refused(put, **{field: "  "}) == "BAD_CHANGE"


@pytest.mark.parametrize("call, args", [("brief_amend", ("scope", "Other text.")), ("replan", ("Do R-1.",)),
                                        ("proposal_applied", ("done",))])
def test_the_lead_does_not_apply_a_card(api, put, call, args):
    a = put()
    api.ok(api.decide(a["id"]))

    with pytest.raises(GateError) as e:
        api.c.portal.call(getattr(api.c.app.state.flow, call), "demo", "A-01", a["id"], *args)

    assert e.value.code == "CARD"


def test_a_rejected_card_reaches_the_lead_with_the_reason(api, conn, put):
    got: list[str] = []

    async def lead(client, text, tools):
        got.append(text)
    api.script.on["lead"] = lead
    a = put()
    stops.lift(conn, "demo")
    conn.commit()
    api.ok(api.decide(a["id"], "reject", note="too expensive"))

    api.until(lambda: any("too expensive" in t for t in got))
    assert any("turned down your card" in t for t in got) and not any("Apply it:" in t for t in got)


@pytest.mark.parametrize("field, length", [("title", 201), ("why", 2001), ("cost", 2001), ("risk", 2001)])
def test_a_text_of_a_card_is_short(put, field, length):
    assert refused(put, **{field: "x" * length}) == "BAD_CHANGE"


def test_a_card_holds_no_local_path(put):
    pl = put(why=f"see {Path.home()}/notes.txt")["payload"]

    assert pl["why"] == "see ~/notes.txt"


def test_an_accepted_card_is_not_handed_to_the_lead_to_apply(api, conn, put):
    got: list[str] = []

    async def lead(client, text, tools):
        got.append(text)
    api.script.on["lead"] = lead
    first, second = put(), lead_chat.send(conn, "demo", "And cut printing.", "t")["id"]
    conn.commit()
    other = put(cut(), message_id=second)
    stops.lift(conn, "demo")
    conn.commit()

    api.ok(api.decide(first["id"]))
    api.ok(api.decide(other["id"], "reject", note="keep it"))  # what reaches the lead after this is after the first

    api.until(lambda: any("keep it" in t for t in got))
    assert not any("Apply it:" in t for t in got)
