"""The merge of a task of the lead's own role, in a project whose lead role also builds: the lead cannot decide it, so
it is a person's. It is never denied without an approval (nobody could merge it) and never the lead's to approve."""

import pytest

from moshpit import audit, db
from moshpit.flow import po
from moshpit.gates import approvals, autonomy
from moshpit.gates.errors import GateError
from tests.test_approvals import bus, pid, set_rules  # noqa: F401  (pid and bus are fixtures)

MARKS = pytest.mark.parametrize("payload", [{}, {"mobile_checked": True}], ids=["plain", "mobile"])


def _own_merge(conn, bus, pid, payload, mode="supervised", rules=()):
    """The lead role is backend-dev, which builds; its task asks for the merge. Returns (result, the lead agent)."""
    set_rules(conn, pid, *rules, autonomy=mode)
    conn.execute("UPDATE project SET lead_role = 'backend-dev' WHERE id = ?", (pid,))
    lead = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'backend-dev'", (pid,)).fetchone()[0]
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, role_id, status, branch, created_by, created_at)"
                 " VALUES (?, 'T-1', 'u1', 'build', 'Add', 'backend-dev', 'review', 'task/T-1', 'po', ?)", (pid, db.now()))
    conn.commit()
    res = approvals.raise_gate(conn, bus, pid, "merge", "Merge task/T-1", task_id="T-1", role="backend-dev",
                               payload=dict(payload))
    return res, lead


def _lead_is_refused(conn, bus, pid, aid, lead):
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, aid, "approve", decider_kind="lead", decider_id=lead, note="fine")
    assert e.value.code in ("SELF_APPROVAL", "HUMAN_ONLY", "NOT_LEAD_MODE")
    assert approvals.get(conn, pid, aid)["status"] == "open"


@MARKS
@pytest.mark.parametrize("rule", [None, "lead", "human"])
def test_it_goes_to_a_person_in_an_autonomous_project(conn, pid, bus, payload, rule):
    rules = [("merge", rule, None, None)] if rule else []
    res, lead = _own_merge(conn, bus, pid, payload, "autonomous", rules)
    assert res.approval and (res.approval["mode"], res.approval["status"]) == ("human", "open")
    _lead_is_refused(conn, bus, pid, res.approval["id"], lead)
    done = approvals.decide(conn, bus, pid, res.approval["id"], "approve", decider_kind="human", decider_id="po")
    assert done["status"] == "approved"


@MARKS
def test_a_switch_to_autonomous_leaves_it_with_the_person(conn, pid, bus, payload):
    res, lead = _own_merge(conn, bus, pid, payload)
    out = autonomy.set_autonomy(conn, bus, pid, "autonomous", actor_id="po")
    assert out["moved_to_lead"] == [] and approvals.get(conn, pid, res.approval["id"])["mode"] == "human"


@MARKS
def test_the_lead_is_refused_also_on_a_row_that_says_lead(conn, pid, bus, payload):
    res, lead = _own_merge(conn, bus, pid, payload, "autonomous")
    conn.execute("UPDATE approval SET mode = 'lead' WHERE project_id = ? AND id = ?", (pid, res.approval["id"]))
    conn.commit()
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, res.approval["id"], "approve", decider_kind="lead", decider_id=lead, note="ok")
    assert e.value.code == "SELF_APPROVAL"


def test_a_deny_rule_still_denies_it(conn, pid, bus):
    res, _ = _own_merge(conn, bus, pid, {}, "autonomous", [("merge", "deny", None, None)])
    assert res.outcome == "denied" and res.approval is None


def test_a_recorded_decision_does_not_answer_it(conn, pid, bus):
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone())
    d = po.add(conn, project, "Merge T-1?", "Yes", kind="gate", by="human", covers="merge T-1")
    audit.record(conn, pid, "recorded decision", "decision", d["id"], {"covers": d["covers"]},
                 actor_type="human", actor_id="po")  # only a cover with this row counts
    conn.commit()
    res, _ = _own_merge(conn, bus, pid, {}, "autonomous")
    assert res.approval and (res.approval["mode"], res.approval["status"]) == ("human", "open")
