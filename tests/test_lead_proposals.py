"""An advisor proposal in autonomous mode goes to the lead first: it may turn down any, and accept one only inside the
agreed scope and cost. Everything else goes to the person."""

import asyncio
import json

import pytest

from moshpit import audit as audit_log
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.test_lead import Crew, env, lead_agent  # noqa: F401  (env is a fixture)

LEAD = "A-01"
PLAIN = {"kind": "change", "title": "Sort the list by date", "why": "It is easier to read.", "effect_goal": "better",
         "effect_cost": "the same", "effect_risk": "low", "changes": "Sort by date in the list.", "confidence": "high"}


def autonomous(env):
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="alex")


def raised(env, **over):
    payload = {**PLAIN, **over}
    return approvals.raise_gate(env.conn, env.bus, "demo", "proposal", f"Change: {payload['title']}", role="advisor",
                                payload=payload).approval


def lead(env, aid, decision="approve", reason="it fits", **kw):
    return asyncio.run(env.mgr.gate.decide(aid, decision, reason, LEAD, project_id="demo", **kw))


def row(env, aid):
    return approvals.get(env.conn, "demo", aid)


def person(env, aid, outcome="approve", note="ok"):
    return approvals.decide(env.conn, env.bus, "demo", aid, outcome, decider_kind="human", decider_id="alex", note=note)


def audit(env, aid):
    return [(r["action"], r["actor_type"], json.loads(r["detail"] or "{}")) for r in env.conn.execute(
        "SELECT action, actor_type, detail FROM audit_event WHERE object_id = ? ORDER BY id", (aid,))]


def test_in_autonomous_mode_the_lead_is_asked_and_accepts_inside_the_scope(env):
    autonomous(env)
    a = raised(env)
    assert a["mode"] == "lead"
    done = lead(env, a["id"], inside_scope=True)
    assert (done["status"], done["decider_kind"], done["decided_by"]) == ("approved", "lead", LEAD)


def test_the_lead_turns_down_any_proposal_with_a_reason(env):
    autonomous(env)
    a = raised(env, kind="pivot", effect_cost="twice the budget")
    done = lead(env, a["id"], "reject", "not what the PO asked for")
    assert (done["status"], done["decision_note"]) == ("rejected", "not what the PO asked for")


def test_turning_down_without_a_reason_is_refused(env):
    autonomous(env)
    a = raised(env)
    with pytest.raises(GateError) as e:
        lead(env, a["id"], "reject", "  ")
    assert e.value.code == "NOTE_REQUIRED" and row(env, a["id"])["status"] == "open"


def test_accepting_without_saying_inside_scope_is_refused(env):
    autonomous(env)
    a = raised(env)
    with pytest.raises(GateError) as e:
        lead(env, a["id"])
    assert e.value.code == "SCOPE_REQUIRED" and row(env, a["id"])["mode"] == "lead"


@pytest.mark.parametrize("over, inside, signal", [
    ({}, False, "not inside the agreed scope"),
    ({"kind": "add"}, True, "a proposal to add"),
    ({"kind": "cut"}, True, "a proposal to cut"),
    ({"kind": "pivot"}, True, "a proposal to pivot"),
    ({"effect_cost": "one paid licence"}, True, "budget or money"),
    ({"changes": "Reword the brief."}, True, "the brief"),
    ({"title": "Drop D-3"}, True, "an earlier decision"),
], ids=["said-outside", "add", "cut", "pivot", "money", "brief", "decision"])
def test_the_lead_is_told_first_and_only_the_second_call_passes_it_on(env, over, inside, signal):
    autonomous(env)
    a = raised(env, **over)
    with pytest.raises(GateError) as e:
        lead(env, a["id"], inside_scope=inside)
    assert e.value.code == "GOES_TO_A_PERSON" and signal in str(e.value)
    assert (row(env, a["id"])["mode"], row(env, a["id"])["status"]) == ("lead", "open")
    passed = lead(env, a["id"], inside_scope=inside, to_person=True)
    assert (passed["mode"], passed["status"]) == ("human", "open") and signal in passed["payload"]["human_reason"]
    assert [x for x in audit(env, a["id"]) if x[0] == "escalated approval" and signal in x[2]["reason"]]
    with pytest.raises(GateError) as e:
        lead(env, a["id"], inside_scope=True)
    assert e.value.code == "HUMAN_ONLY"
    assert person(env, a["id"])["status"] == "approved"


def test_a_passed_on_proposal_stays_with_the_person_and_other_work_goes_on(env):
    autonomous(env)
    task = env.task("Write docs", status="building")
    a = raised(env, kind="add")
    lead(env, a["id"], inside_scope=True, to_person=True)
    other = raised(env)
    assert lead(env, other["id"], inside_scope=True)["status"] == "approved"
    assert env.conn.execute("SELECT status FROM task WHERE project_id = 'demo' AND id = ?", (task,)).fetchone()[0] \
        == "building"
    set_autonomy(env.conn, env.bus, "demo", "supervised", actor_id="alex")
    autonomous(env)
    assert row(env, a["id"])["mode"] == "human"


def test_two_proposals_at_once_are_decided_one_by_one(env):
    autonomous(env)
    a, b = raised(env), raised(env, title="Show the time too")
    assert (a["mode"], b["mode"]) == ("lead", "lead")
    assert lead(env, b["id"], "reject", "not needed")["status"] == "rejected"
    assert row(env, a["id"])["status"] == "open"
    assert lead(env, a["id"], inside_scope=True)["status"] == "approved"


def test_supervised_mode_asks_the_person_and_the_lead_cannot_decide(env):
    a = raised(env)
    assert a["mode"] == "human"
    with pytest.raises(GateError) as e:
        lead(env, a["id"], inside_scope=True)
    assert e.value.code == "NOT_LEAD_MODE" and row(env, a["id"])["status"] == "open"


def test_an_outside_agent_never_decides_a_proposal(env):
    autonomous(env)
    a = raised(env)
    with pytest.raises(GateError) as e:
        approvals.decide(env.conn, env.bus, "demo", a["id"], "reject", decider_kind="mcp", decider_id="po-1",
                         note="no", reason="no")
    assert e.value.code == "HUMAN_ONLY" and row(env, a["id"])["status"] == "open"


def test_a_note_of_a_person_lets_the_lead_bring_the_brief_in_line(env):
    autonomous(env)
    asked = raised(env)
    person(env, asked["id"], note="the brief has to say dates")
    a = raised(env, changes="Bring the brief in line.")
    assert lead(env, a["id"], inside_scope=True, person_note=asked["id"])["status"] == "approved"


@pytest.mark.parametrize("ref", ["AP-999", "D-999", "own", "lead", "money"])
def test_a_note_that_is_not_a_persons_does_not_count(env, ref):
    autonomous(env)
    by_lead = raised(env)
    lead(env, by_lead["id"], inside_scope=True)
    asked = raised(env)
    person(env, asked["id"], note="yes")
    a = raised(env, changes="Bring the brief in line.", **({"effect_cost": "more budget"} if ref == "money" else {}))
    note = {"own": a["id"], "lead": by_lead["id"], "money": asked["id"]}.get(ref, ref)
    with pytest.raises(GateError) as e:
        lead(env, a["id"], inside_scope=True, person_note=note)
    assert e.value.code == "GOES_TO_A_PERSON" and row(env, a["id"])["status"] == "open"


def test_a_note_that_was_reversed_or_replaced_does_not_count(env):
    autonomous(env)
    reversed_note = raised(env)
    person(env, reversed_note["id"], note="yes")
    env.conn.execute("UPDATE approval SET status = 'reversed' WHERE project_id = 'demo' AND id = ?",
                     (reversed_note["id"],))
    replaced = raised(env)
    person(env, replaced["id"], note="yes")
    for action, obj, detail in (("recorded decision", "D-90", {"approval": replaced["id"]}),
                                ("overrode decision", "D-90", {"new": "D-91"})):
        audit_log.record(env.conn, "demo", action, "decision", obj, detail)
    env.conn.commit()
    a = raised(env, changes="Bring the brief in line.")
    for note in (reversed_note["id"], replaced["id"], "D-90"):
        with pytest.raises(GateError) as e:
            lead(env, a["id"], inside_scope=True, person_note=note)
        assert e.value.code == "GOES_TO_A_PERSON"
    assert lead(env, a["id"], inside_scope=True, person_note="D-91")["status"] == "approved"


def test_no_answer_in_time_gives_it_to_the_person_with_a_line_in_the_log(env):
    autonomous(env)
    a = raised(env)
    clock = {"t": 0.0}
    agent = lead_agent(env, clock=lambda: clock["t"])
    clock["t"] = 10**11
    assert a["id"] in agent.escalate_unanswered()
    new = row(env, a["id"])
    assert new["mode"] == "human" and new["payload"]["human_reason"].startswith("the lead agent did not answer in ")
    assert new["payload"]["human_reason"].endswith(" minutes")
    assert [x for x in audit(env, a["id"]) if x[0] == "escalated approval" and x[1] == "moshpit"]
    assert person(env, a["id"], "reject", "no")["status"] == "rejected"


def test_a_proposal_raised_while_the_lead_changes_sessions_waits_for_the_new_one(env):
    autonomous(env)
    crew = Crew(env)

    async def go():
        agent = lead_agent(env)
        await agent.ensure("demo")
        await env.until(lambda: crew.lead_prompts)
        first = env.mgr.lead_runs("demo")[0][1]
        switch = asyncio.create_task(agent.handoff("demo", "merged_tasks", force=True))
        a = raised(env)
        await agent.on_lead_approval("demo", a["id"])
        await switch
        await env.until(lambda: env.mgr.lead_runs("demo") and env.mgr.lead_runs("demo")[0][1] != first)
        now = row(env, a["id"])
        assert (now["mode"], now["status"]) == ("lead", "open")
        await agent.stop()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert any(env.q("SELECT id FROM approval WHERE project_id = 'demo' AND gate = 'proposal'")[0]["id"] in p
               for p in crew.lead_prompts[1:])
