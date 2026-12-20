"""Crew questions carry a kind. how, what and why go to the lead seat of an autonomous project; every other
question goes to the human, with the reason why it needs the human."""
import pytest

from moshpit.events import EventBus
from moshpit.gates import approvals, questions, routing
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.test_approvals import LEAD, set_rules

DEV = "A-05"
NOT_CLASSIFIED = "not classified"
AGENT_KINDS = ("how", "what", "why")
RESERVED = ("outward", "budget_limits", "goal_change", "security_exception", "legal", "irreversible")


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def role_of(conn, agent):
    return conn.execute("SELECT role_id FROM agent WHERE project_id = 'demo' AND id = ?", (agent,)).fetchone()[0]


def batch_question(conn, pid, kind=..., agent=DEV):
    raw = {"question": "Which index should the search use?", "why": "It decides the speed.", "suggested_answer": "btree"}
    if kind is not ...:
        raw["kind"] = kind
    return questions.raise_batch(conn, EventBus(), pid, questions.check_batch([raw]), role=role_of(conn, agent),
                                 agent_id=agent, run_id=None, task_id=None)[0]


def autonomous(conn, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), ("question", "human", None, None), autonomy="autonomous")


@pytest.mark.parametrize("kind", AGENT_KINDS)
def test_a_how_what_or_why_question_goes_to_the_lead_of_an_autonomous_project(conn, pid, kind):
    autonomous(conn, pid)
    a = batch_question(conn, pid, kind)
    assert a["mode"] == "lead" and a["payload"]["kind"] == kind and not a["payload"].get("human_reason")
    done = approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="lead", decider_id=LEAD,
                            note="the plan says so", answer="btree")
    assert done["status"] == "answered"


@pytest.mark.parametrize("kind", [..., None, "", "HOW", "nonsense", 7, ["how"]])
def test_a_question_with_no_or_an_unknown_kind_goes_to_the_human_as_not_classified(conn, pid, kind):
    autonomous(conn, pid)
    a = batch_question(conn, pid, kind)
    assert a["mode"] == "human" and a["status"] == "open"
    assert a["payload"]["human_reason"] == NOT_CLASSIFIED and a["payload"]["kind"] is None  # the input is not kept


@pytest.mark.parametrize("kind", RESERVED)
def test_an_owner_reserved_question_goes_to_the_human_with_its_reason(conn, pid, kind):
    autonomous(conn, pid)
    a = batch_question(conn, pid, kind)
    assert a["mode"] == "human" and a["payload"]["kind"] == kind
    assert a["payload"]["human_reason"] == routing.human_reason(kind) != NOT_CLASSIFIED


def test_a_supervised_project_keeps_every_question_with_the_human_and_says_why(conn, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), autonomy="supervised")
    a = batch_question(conn, pid, "how")
    assert a["mode"] == "human"
    assert "supervised" in a["payload"]["human_reason"]


def test_a_question_the_lead_asks_is_not_lost_or_answered_by_the_lead(conn, pid):
    autonomous(conn, pid)
    for kind in ("how", "legal", ...):
        a = batch_question(conn, pid, kind, agent=LEAD)
        assert a["mode"] == "human" and a["status"] == "open" and a["payload"]["human_reason"]
    assert "lead" in batch_question(conn, pid, "how", agent=LEAD)["payload"]["human_reason"]


def test_a_how_question_goes_to_the_human_when_no_agent_holds_the_lead_role(conn, pid):
    autonomous(conn, pid)
    conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = ? AND role_id = "
                 "(SELECT lead_role FROM project WHERE id = ?)", (pid, pid))
    conn.commit()
    a = batch_question(conn, pid, "how")
    assert a["mode"] == "human" and "lead" in a["payload"]["human_reason"]


@pytest.fixture
def flow_env(build_api):
    client, f = build_api(auto_review=False)
    with client:
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
        yield f


def po_ask(f, question, kind=..., blocking=True):
    extra = {} if kind is ... else {"kind": kind}
    return f.c.app.state.flow.ask_po("demo", "A-06", "x", None, "frontend-dev", question, "", [], "go with yes", blocking,
                                     **extra)["approval"]


def test_a_blocking_question_from_a_builder_follows_its_kind(flow_env):
    """A blocking ask with kind how used to wait for the human only because it was blocking."""
    f = flow_env
    how = po_ask(f, "Which library formats dates here?", "how")
    assert how["mode"] == "lead" and how["payload"]["blocking"] is True and how["payload"]["kind"] == "how"
    plain = po_ask(f, "Should a cancelled booking free the slot?")
    assert plain["mode"] == "human" and plain["payload"]["human_reason"] == NOT_CLASSIFIED
    legal = po_ask(f, "May we store the customer's passport?", "legal")
    assert legal["mode"] == "human" and legal["payload"]["human_reason"] == routing.human_reason("legal")


def test_a_non_blocking_question_follows_its_kind_too(flow_env):
    f = flow_env
    assert po_ask(f, "What should the button say?", "what", blocking=False)["mode"] == "lead"
    assert po_ask(f, "Why is the page slow?", None, blocking=False)["mode"] == "human"


def test_the_lead_message_for_a_crew_question_says_to_answer_it(conn, pid):
    from moshpit.digest import approval_message

    autonomous(conn, pid)
    a = batch_question(conn, pid, "how")
    text = approval_message(conn, pid, a["id"])
    assert f"moshpit_answer({a['id']}" in text and "moshpit_decide" not in text
    assert "moshpit_escalate" in text


def test_the_queue_counts_the_questions_an_agent_seat_decided(flow_env):
    import asyncio

    f = flow_env
    gate = f.c.app.state.gate_client
    count = lambda: f.get("/approvals?status=open").json()["crew_answered"]  # noqa: E731
    assert count() == 0
    answered, rejected = po_ask(f, "Which lib?", "how"), po_ask(f, "Which cache?", "what", blocking=False)
    for_human = po_ask(f, "May we store passports?", "legal")
    assert [a["mode"] for a in (answered, rejected, for_human)] == ["lead", "lead", "human"]
    assert count() == 0                                           # raised, not decided
    asyncio.run(gate.answer(answered["id"], "Use date-fns", "it is already a dependency", "A-01", project_id="demo"))
    assert count() == 1
    asyncio.run(gate.decide(rejected["id"], "reject", "leave it to the plan", "A-01", project_id="demo"))
    assert count() == 2                                           # a rejection by the lead is a decision too
    f.ok(f.decide(for_human["id"], "answer", answer="No"))
    assert count() == 2                                           # a human answer is not the crew's
    f.ok(f.post(f"/approvals/{rejected['id']}/reverse", {"note": "the PO overrules"}))
    assert count() == 1                                           # overruled by the human: no longer the crew's
    tool = f.ok(f.post("/approvals", {"gate": "risky", "title": "Allow Bash(ls)", "agent_id": "A-06", "action": "Bash(ls)"}), 201)
    asyncio.run(gate.decide(tool["id"], "reject", "not needed", "A-01", project_id="demo"))
    assert tool["mode"] == "lead" and count() == 1                # a rejected tool approval is not a question
    stuck = f.ok(f.post("/approvals", {"gate": "stuck", "title": "Q", "agent_id": "A-06",
                                       "payload": {"question": "Which port?", "kind": "how"}}), 201)
    asyncio.run(gate.answer(stuck["id"], "8080", "the plan says so", "A-01", project_id="demo"))
    assert stuck["mode"] == "lead" and count() == 2               # a numbered batch question is
