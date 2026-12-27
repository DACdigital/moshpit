"""What the lead may name as the source of a change of the brief: an accepted proposal, or a decision of the person."""

import sqlite3

import pytest

from moshpit.flow import discovery
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.workers.mcp import build_tools
from tests.test_advisor import build  # noqa: F401
from tests.test_autopilot_advance import flow  # noqa: F401
from tests.test_lead_proposals import PLAIN

NEW = "Also print the sum as JSON."


def amend(f, aid):
    return f.c.portal.call(f.c.app.state.flow.brief_amend, "demo", "A-01", aid, "scope", NEW)


def scope(f):
    return discovery.read_sections(f.repo, "brief")["scope"]


def the_persons_gate(f):
    """The Discovery gate, which the person approved."""
    return f.sql("SELECT id FROM approval WHERE project_id = 'demo' AND gate = 'phase'")[0]["id"]


def stored_as(f, aid, status, decider):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET status = ?, decider_kind = ? WHERE project_id = 'demo' AND id = ?",
                  (status, decider, aid))
        c.commit()


@pytest.mark.parametrize("status", ["approved", "answered"])
def test_a_decision_of_the_person_is_a_source(flow, status):
    aid = the_persons_gate(flow)
    stored_as(flow, aid, status, "human")

    assert aid in amend(flow, aid)

    assert scope(flow) == NEW
    row = flow.sql("SELECT object_id, detail FROM audit_event WHERE action = 'amended brief'")
    assert [(r["object_id"], '"scope"' in r["detail"]) for r in row] == [(aid, True)]


@pytest.mark.parametrize("status, decider", [
    ("approved", "lead"), ("answered", "lead"), ("approved", "auto"), ("approved", "reviewer"), ("approved", "mcp"), ("reversed", "lead"),
    ("rejected", "human"), ("withdrawn", "human"), ("open", None)])
def test_what_the_person_did_not_decide_is_no_source(flow, status, decider):
    aid = the_persons_gate(flow)
    before = scope(flow)
    stored_as(flow, aid, status, decider)

    with pytest.raises(GateError) as e:
        amend(flow, aid)

    assert e.value.code == "NOT_A_SOURCE"
    assert scope(flow) == before


def answered_by_the_person(f):
    """(approval, decision) of a question that the person answered."""
    out = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.1", None, "lead", "Which output format?", "", ["text", "JSON"],
                                    "text", False, None)
    aid = out["approval"]["id"]
    f.ok(f.post(f"/approvals/{aid}/decide", {"outcome": "answer", "answer": "text"}))
    return aid, f.get("/decisions").json()["items"][0]["id"]


@pytest.mark.parametrize("decider", ["human", "lead"])
def test_an_answer_that_was_replaced_later_is_no_source(flow, decider):
    aid, did = answered_by_the_person(flow)
    before = scope(flow)
    flow.ok(flow.post(f"/decisions/{did}/override", {"answer": "JSON"}), 201)
    stored_as(flow, aid, "answered", decider)  # who gave the first answer does not matter once it is replaced

    with pytest.raises(GateError) as e:
        amend(flow, aid)

    assert e.value.code == "ANSWER_REPLACED"
    assert "moshpit_ask_po, as a new question, for example whether this section may change" in e.value.message
    assert scope(flow) == before


def test_the_way_the_refusal_names_gives_the_lead_a_source(flow):
    """The same question again is answered from the record and names no approval; a new one goes to the person."""
    aid, did = answered_by_the_person(flow)
    flow.ok(flow.post(f"/decisions/{did}/override", {"answer": "JSON"}), 201)
    service = flow.c.app.state.flow
    with service.conn() as c:
        set_autonomy(c, service.bus, "demo", "autonomous", actor_id="alex")

    def ask(question):
        return service.ask_po("demo", "A-01", "A-01.1", None, "lead", question, "", ["yes", "no"], "yes", False, None)

    assert "approval" not in ask("Which output format?")
    new = ask("May the scope section say that the output is JSON?")["approval"]
    assert new["mode"] == "human"
    flow.ok(flow.post(f"/approvals/{new['id']}/decide", {"outcome": "answer", "answer": "yes"}))

    assert new["id"] in amend(flow, new["id"])
    assert scope(flow) == NEW


def test_an_answer_of_the_person_that_stands_is_a_source_beside_a_replaced_one(flow):
    first, did = answered_by_the_person(flow)
    flow.ok(flow.post(f"/decisions/{did}/override", {"answer": "JSON"}), 201)

    amend(flow, the_persons_gate(flow))

    assert scope(flow) == NEW


def copy_row(c, table, where, **changed):
    cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]
    values = ", ".join(repr(changed[n]) if n in changed else n for n in cols)
    c.execute(f"INSERT INTO {table} ({', '.join(cols)}) SELECT {values} FROM {table} WHERE {where}")


def test_a_decision_of_another_project_is_not_found(flow):
    before = scope(flow)
    with flow.c.app.state.flow.conn() as c:
        copy_row(c, "project", "id = 'demo'", id="other", uid="other-uid")
        copy_row(c, "approval", "project_id = 'demo' AND gate = 'phase'", project_id="other", id="AP-77",
                 uid="other-77")
        c.commit()

    with pytest.raises(GateError) as e:
        amend(flow, "AP-77")

    assert e.value.code == "APPROVAL_NOT_FOUND"
    assert scope(flow) == before


def watch_the_lock(monkeypatch, name):
    """Wrap a writer of `discovery`: while it runs, see whether another connection could start a write."""
    seen = []
    write = getattr(discovery, name)

    def watched(conn, *args, **kw):
        path = conn.execute("PRAGMA database_list").fetchone()["file"]
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen.append("another writer got in")
        except sqlite3.OperationalError:
            seen.append("locked")
        finally:
            other.close()
        return write(conn, *args, **kw)

    monkeypatch.setattr(discovery, name, watched)
    return seen


def test_nothing_can_change_the_source_before_the_brief_is_written(flow, monkeypatch):
    aid = the_persons_gate(flow)
    seen = watch_the_lock(monkeypatch, "update_section")
    amend(flow, aid)

    assert seen == ["locked"]


def test_a_proposal_the_lead_accepted_alone_is_no_source_for_the_tool(build):
    f = build
    flow_, gate, out = f.c.app.state.flow, f.c.app.state.gate_client, []
    before = discovery.read_sections(f.repo, "brief").get("scope")

    async def lead(client, text, tools):
        if "You accepted advisor proposal" in text:
            tool = next(t for t in build_tools(tools, True, "lead") if t.name == "moshpit_brief_amend")
            aid = text.split("advisor proposal ")[1].split(" ")[0]
            out.append(await tool.handler({"source_id": aid, "section": "scope", "text": NEW}))

    f.script.on["lead"] = lead
    with flow_.conn() as c:
        set_autonomy(c, flow_.bus, "demo", "autonomous", actor_id="alex")
        aid = approvals.raise_gate(c, flow_.bus, "demo", "proposal", "Change: sort", role="advisor",
                                   payload=PLAIN).approval["id"]
    f.c.portal.call(lambda: gate.decide(aid, "approve", "it fits", "A-01", project_id="demo", inside_scope=True))

    f.until(lambda: out, "the lead's call")

    assert out[0].get("is_error") and "accepted without a person" in out[0]["content"][0]["text"]
    assert discovery.read_sections(f.repo, "brief").get("scope") == before
