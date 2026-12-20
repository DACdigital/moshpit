"""The po decider (schema v27): an approval set to po is decided only by the po agent, and owner-reserved or
unclassified questions stay with the human whatever the decider is. Nothing routes to po in this slice, so the
tests set the mode the way a routed gate will: by hand."""
import pytest

from moshpit.events import EventBus
from moshpit.gates import approvals, tasks
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.test_approvals import LEAD, DEV, audit_actions, raise_, set_rules
from tests.test_question_routing import QUESTION_GATES, RESERVED

PO = "A-15"  # template: the po-agent agent


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def po_approval(conn, pid, gate="question", kind="what", agent_id=DEV, **kw):
    """An agent raises a gate that routing hands to an agent seat, then the approval is set to po — the way a
    routed gate will be once routing knows the po seat."""
    set_rules(conn, pid, (gate, "human", None, None), autonomy="autonomous")
    res = approvals.raise_gate(conn, EventBus(), pid, gate, "Q", agent_id=agent_id,
                               payload={"question": "Which scope comes first?", "kind": kind}, **kw)
    assert res.outcome == "pending"
    conn.execute("UPDATE approval SET mode = 'po' WHERE id = ?", (res.approval["id"],))
    conn.commit()
    return res.approval


def test_po_answers_a_question_set_to_it(conn, pid):
    a = po_approval(conn, pid)
    out = approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=PO,
                           note="the charter says so", answer="Start with the export path.")
    assert out["status"] == "answered" and out["decider_kind"] == "po" and out["decided_by"] == PO
    assert audit_actions(conn)[-1] == "answered approval"
    actor = conn.execute("SELECT actor_type, actor_id FROM audit_event ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(actor) == ("agent", PO)  # the po seat is an agent on the record, not a human


@pytest.mark.parametrize("mode", ["lead", "human"])
def test_po_is_refused_when_the_approval_is_not_set_to_po(conn, pid, mode):
    a = po_approval(conn, pid)
    conn.execute("UPDATE approval SET mode = ? WHERE id = ?", (mode, a["id"]))
    conn.commit()
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=PO, answer="x")
    assert e.value.code == "NOT_PO_MODE"


def test_po_is_refused_for_an_agent_that_is_not_the_po_agent(conn, pid):
    a = po_approval(conn, pid)
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=LEAD, answer="x")
    assert e.value.code == "NOT_PO"


def test_po_cannot_decide_a_question_it_raised(conn, pid):
    a = po_approval(conn, pid, agent_id=PO)
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=PO, answer="x")
    assert e.value.code == "SELF_APPROVAL"


def test_po_cannot_decide_a_question_its_role_raised(conn, pid):
    a = po_approval(conn, pid, agent_id=DEV)
    conn.execute("UPDATE agent SET role_id = 'po-agent' WHERE project_id = ? AND id = ?", (pid, DEV))
    conn.commit()
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=PO, answer="x")
    assert e.value.code == "SELF_APPROVAL"


@pytest.mark.parametrize("gate", QUESTION_GATES)
@pytest.mark.parametrize("kind", [*RESERVED, "nonsense", None])
@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_a_po_decider_is_refused_on_a_reserved_or_unclassified_question(conn, pid, gate, kind, autonomy):
    set_rules(conn, pid, (gate, "human", None, None), autonomy=autonomy)
    res = approvals.raise_gate(conn, EventBus(), pid, gate, "Q", agent_id=DEV,
                               payload={"question": "Who owns this call?", "kind": kind})
    assert res.outcome == "pending" and res.approval["mode"] == "human"
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, res.approval["id"], "answer", decider_kind="po", decider_id=PO,
                         note="n", answer="yes")
    assert e.value.status == 403 and e.value.code == "HUMAN_ONLY"


def test_human_takes_over_an_open_po_question(conn, pid):
    a = po_approval(conn, pid)
    out = approvals.take_over(conn, EventBus(), pid, a["id"], decider_id="marek")
    assert out["mode"] == "human" and out["status"] == "open"
    with pytest.raises(GateError) as e:
        approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="po", decider_id=PO, answer="x")
    assert e.value.code == "NOT_PO_MODE"  # the po seat no longer decides it
    done = approvals.decide(conn, EventBus(), pid, a["id"], "answer", decider_kind="human", decider_id="marek",
                            answer="yes")
    assert done["status"] == "answered"


def test_human_reverses_a_po_decision(conn, pid):
    set_rules(conn, pid, ("spec", "human", None, None), autonomy="autonomous")
    a = raise_(conn, EventBus(), pid, "spec", agent_id=DEV).approval["id"]
    conn.execute("UPDATE approval SET mode = 'po' WHERE id = ?", (a,))
    conn.commit()
    out = approvals.decide(conn, EventBus(), pid, a, "approve", decider_kind="po", decider_id=PO, note="ok")
    assert out["status"] == "approved" and out["decider_kind"] == "po"
    rev = approvals.reverse(conn, EventBus(), pid, a, decider_id="marek", note="wrong call")
    assert rev["status"] == "reversed" and rev["decider_kind"] == "po"


def test_po_escalates_to_the_human(conn, pid):
    a = po_approval(conn, pid)
    out = approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=PO, decider_kind="po",
                             note="outside the charter")
    assert out["escalated"] == 1 and out["mode"] == "human" and out["status"] == "open"
    assert out["decision_note"] == "outside the charter"
    assert audit_actions(conn)[-1] == "escalated approval"


def test_po_escalation_parks_the_task_like_the_lead(conn, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), autonomy="autonomous")
    t = tasks.create_task(conn, pid, "t", actor_id="m")
    for to in ("spec", "ready", "building"):
        tasks.transition(conn, EventBus(), pid, t, to, actor_id="m", via_gate=True)
    a = po_approval(conn, pid, gate="stuck", task_id=t)
    approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=PO, decider_kind="po", note="cannot decide")
    row = conn.execute("SELECT status, status_before_stuck FROM task WHERE id = ?", (t,)).fetchone()
    assert tuple(row) == ("stuck", "building")
    assert "parked task" in audit_actions(conn)


def test_po_escalation_is_refused_for_an_agent_that_is_not_the_po_agent(conn, pid):
    a = po_approval(conn, pid)
    with pytest.raises(GateError) as e:
        approvals.escalate(conn, EventBus(), pid, a["id"], decider_id=LEAD, decider_kind="po", note="x")
    assert e.value.code == "NOT_PO"