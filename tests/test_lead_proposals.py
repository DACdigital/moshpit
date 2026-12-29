"""An advisor proposal in autonomous mode goes to the lead first: it may turn down any, and accept one only inside the
agreed scope and cost. Everything else goes to the person."""

import asyncio
import json

import pytest

from moshpit import digest
from moshpit.flow import discovery, po
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.workers.mcp import build_tools
from tests.test_advisor import CHECK, READ, build  # noqa: F401  (build and env are fixtures)
from tests.test_lead import Crew, env, lead_agent  # noqa: F401

LEAD = "A-01"
PLAIN = {"kind": "change", "title": "Sort the list by date", "why": "It is easier to read.", "effect_goal": "better",
         "effect_cost": "the same", "effect_risk": "low", "changes": "Sort by date in the list.", "confidence": "high",
         "cost_change": "same", "touches": []}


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
    ({"effect_cost": "500 euros"}, True, "budget or money"),
    ({"effect_cost": "+500EUR"}, True, "budget or money"),
    ({"effect_cost": "about 60 h more"}, True, "costs more"),
    ({"effect_cost": "+2 days"}, True, "costs more"),
    ({"effect_cost": "twice the hours"}, True, "costs more"),
    ({"cost_change": "more"}, True, "costs more"),
    ({"cost_change": None}, True, "does not say whether the cost"),
    ({"cost_change": "about the same"}, True, "does not say whether the cost"),
    ({"touches": None}, True, "does not say whether it changes"),
    ({"touches": "none"}, True, "does not say whether it changes"),
    ({"touches": ["model"]}, True, "it changes: model"),
    ({"touches": ["worker_type", "brief"]}, True, "it changes: worker_type, brief"),
    ({"touches": ["something else"]}, True, "it changes: something else"),
    ({"changes": "Run the builders on Haiku."}, True, "it names a role"),
    ({"title": "Let Codex do the reviews"}, True, "it names a role"),
    ({"changes": "Run the builders on a cheaper model."}, True, "it names a role"),
    ({"title": "Change the worker type of the reviewer"}, True, "it names a role"),
    ({"changes": "Give the reviewer role a new prompt."}, True, "it names a role"),
    ({"changes": "Reword the brief."}, True, "the brief"),
    ({"title": "Drop D-3"}, True, "an earlier decision"),
], ids=["said-outside", "add", "cut", "pivot", "money", "euros", "eur", "hours-more", "days-plus", "twice", "field-more",
        "no-cost-field", "odd-cost-field", "no-list", "not-a-list", "list-model", "list-two", "list-unknown", "haiku",
        "codex", "model",
        "worker-type", "prompt", "brief", "decision"])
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


@pytest.mark.parametrize("cost", ["the same", "no extra cost", "About 8 h less"])
def test_a_cost_that_is_not_higher_stays_with_the_lead(env, cost):
    autonomous(env)
    assert lead(env, raised(env, effect_cost=cost)["id"], inside_scope=True)["status"] == "approved"


@pytest.mark.parametrize("field", ["cost_change", "touches"])
def test_a_proposal_without_a_fixed_field_goes_to_a_person(env, field):
    autonomous(env)
    payload = {k: v for k, v in PLAIN.items() if k != field}  # one raised before the fields existed
    a = approvals.raise_gate(env.conn, env.bus, "demo", "proposal", "Change: sort", role="advisor",
                             payload=payload).approval
    with pytest.raises(GateError) as e:
        lead(env, a["id"], inside_scope=True)
    assert e.value.code == "GOES_TO_A_PERSON"


@pytest.mark.parametrize("stated", [{"cost_change": "less", "touches": []}, {}], ids=["stated", "not-stated"])
def test_the_advisors_fields_reach_the_gate(build, stated):
    f = build
    flow, gate = f.c.app.state.flow, f.c.app.state.gate_client
    with flow.conn() as c:
        set_autonomy(c, flow.bus, "demo", "autonomous", actor_id="alex")
    args = [PLAIN[k] for k in ("kind", "title", "why", "effect_goal", "effect_cost", "effect_risk", "changes",
                               "confidence")]
    a = flow.propose("demo", "A-09", "R-9", *args, **stated)  # not the lead: it cannot decide its own
    decide = lambda: gate.decide(a["id"], "approve", "it fits", LEAD, project_id="demo", inside_scope=True)  # noqa: E731
    if stated:
        assert f.c.portal.call(decide)["status"] == "approved"
    else:
        with pytest.raises(GateError) as e:
            f.c.portal.call(decide)
        assert e.value.code == "GOES_TO_A_PERSON"


def test_the_two_fields_get_through_the_advisors_tool(build):
    f = build

    async def propose(client, text, tools):
        if text.startswith("Advisor check"):
            tool = next(t for t in build_tools(tools, role_id="advisor") if t.name == "moshpit_propose")
            await tool.handler({**PLAIN, "cost_change": "less", "touches": ["model"]})
            await tools.advisor_report(READ, CHECK, "advice given")
    f.script.on["advisor"] = propose
    f.ok(f.post("/advisor", {}), 201)
    a = f.until(lambda: f.get("/inbox").json()["proposals"], "a proposal")[0]
    assert (a["payload"]["cost_change"], a["payload"]["touches"]) == ("less", ["model"])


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


def test_the_record_keeps_what_the_lead_said_about_scope_and_why(env):
    autonomous(env)
    a = raised(env)
    lead(env, a["id"], inside_scope=True, reason="small and asked for")
    assert [x for x in audit(env, a["id"]) if x[0] == "approved approval" and x[1] == "agent"
            and (x[2]["inside_scope"], x[2]["note"]) == (True, "small and asked for")]
    b = raised(env, kind="add")
    lead(env, b["id"], inside_scope=False, to_person=True, reason="worth it")
    assert [x for x in audit(env, b["id"]) if x[0] == "escalated approval"
            and "inside_scope false" in x[2]["note"] and "worth it" in x[2]["note"]]


def test_a_proposal_the_lead_passed_on_by_itself_does_not_come_back(env):
    autonomous(env)
    a = raised(env)
    approvals.escalate(env.conn, env.bus, "demo", a["id"], decider_id=LEAD, note="the PO should see this")
    set_autonomy(env.conn, env.bus, "demo", "supervised", actor_id="alex")
    autonomous(env)
    assert row(env, a["id"])["mode"] == "human"


def test_the_lead_is_shown_the_whole_proposal(env):
    autonomous(env)
    a = raised(env, why="why " * 200 + "the end", effect_risk="risk at the end")
    text = digest.approval_message(env.conn, "demo", a["id"])
    assert "the end" in text and "risk at the end" in text and "inside_scope" in text


def test_the_words_at_the_end_of_a_long_proposal_reach_the_lead(env):
    autonomous(env)
    a = raised(env, changes="Sort by date. " + "Keep the columns. " * 200 + "Then delete the old lists.")
    assert "Then delete the old lists." in digest.approval_message(env.conn, "demo", a["id"])
    assert "Then delete the old lists." in digest.build_digest(env.conn, "demo")


def test_a_proposal_of_the_lead_goes_to_the_person_and_the_lead_cannot_decide_it(env):
    autonomous(env)
    a = approvals.raise_gate(env.conn, env.bus, "demo", "proposal", "Change: sort", role="lead", agent_id=LEAD,
                             payload=PLAIN).approval
    assert a["mode"] == "human" and "the lead made it" in a["payload"]["human_reason"]
    with pytest.raises(GateError):
        lead(env, a["id"], inside_scope=True)
    assert row(env, a["id"])["status"] == "open"


@pytest.mark.parametrize("by_person", [False, True], ids=["lead", "person"])
def test_the_brief_changes_only_for_a_proposal_a_person_accepted(build, by_person):
    f = build
    flow, gate, told = f.c.app.state.flow, f.c.app.state.gate_client, []

    async def listen(client, text, tools):
        told.append(text)
    f.script.on["lead"] = listen
    with flow.conn() as c:
        set_autonomy(c, flow.bus, "demo", "autonomous", actor_id="alex")
        a = approvals.raise_gate(c, flow.bus, "demo", "proposal", "Change: sort", role="advisor", payload=PLAIN).approval
    if by_person:
        f.ok(f.decide(a["id"], note="yes"))
    else:
        f.c.portal.call(lambda: gate.decide(a["id"], "approve", "it fits", LEAD, project_id="demo", inside_scope=True))
    said = f.until(lambda: next((t for t in told if f"accepted advisor proposal {a['id']}" in t), None), "lead told")
    d = next(d for d in po.list_decisions(f.repo) if d["approval_id"] == a["id"])
    assert d["by"].split(",")[0] == ("human" if by_person else "lead (autonomous)")
    assert ("The PO accepted" if by_person else "You accepted") in said
    assert ("moshpit_brief_amend" in said) is by_person
    if by_person:
        assert f.c.portal.call(flow.brief_amend, "demo", LEAD, a["id"], "scope", "Sorted by date.")
    else:
        with pytest.raises(GateError) as e:
            f.c.portal.call(flow.brief_amend, "demo", LEAD, a["id"], "scope", "Card payments.")
        assert e.value.code == "PERSON_NOT_ASKED"
        assert "Card payments." not in discovery.read_sections(f.repo, "brief").get("scope", "")
        assert f.c.portal.call(flow.proposal_applied, "demo", LEAD, a["id"], "no brief change").endswith("applied.")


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
