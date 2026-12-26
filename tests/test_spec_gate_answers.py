"""The lead's answers on spec gates, straight through the engine: a builder's own plan is a spec gate without a roadmap
item, and what a person decides about another spec does not end a hold."""

import pytest

from moshpit import audit, db
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_approvals import DEV, LEAD, bus, pid, raise_, set_rules  # noqa: F401

PLAN = {"tool": "ExitPlanMode", "plan": "1. do it"}


def add_task(conn, pid, tid, status, item=None):
    conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                 " created_at) VALUES (?,?,?,?,'build','Add','backend-dev',?,?,'po',?)",
                 (pid, tid, "u" + tid, item, status, "task/" + tid, db.now()))
    conn.commit()


def plan_gate(conn, bus, pid, tid):
    add_task(conn, pid, tid, "building")
    return raise_(conn, bus, pid, task_id=tid, agent_id=DEV, payload=PLAN).approval["id"]


def lead(conn, bus, pid, aid, decision):
    return approvals.decide(conn, bus, pid, aid, decision, decider_kind="lead", decider_id=LEAD, note="too wide")


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
@pytest.mark.parametrize("outcome, status", [("approve", "approved"), ("reject", "rejected"), ("withdraw", "open")])
def test_a_builders_plan_is_not_part_of_the_spec_rules(conn, bus, pid, autonomy, outcome, status):  # noqa: F811
    set_rules(conn, pid, ("spec", "lead", None, None), autonomy=autonomy)
    first, second = plan_gate(conn, bus, pid, "T-1"), plan_gate(conn, bus, pid, "T-2")
    lead(conn, bus, pid, first, "approve")

    if outcome == "withdraw":  # no approved text to go back to: refused, also for a person
        with pytest.raises(GateError, match="cannot be withdrawn"):
            approvals.decide(conn, bus, pid, second, outcome, decider_kind="human", decider_id="po", note="gone")
        conn.rollback()
    else:
        lead(conn, bus, pid, second, outcome)

    assert approvals.get(conn, pid, second)["status"] == status
    assert [r["status"] for r in conn.execute("SELECT status FROM task")] == ["building", "building"]
    assert not conn.execute("SELECT 1 FROM audit_event WHERE action = 'spec sent back after its build started'").fetchone()
    assert approvals.lead_spec_rounds(conn, pid)[0] == 0


def two_specs(conn, bus, pid):
    """R-1 with two approvals, R-2 with one."""
    set_rules(conn, pid, ("spec", "lead", None, None), autonomy="autonomous")
    conn.execute("INSERT INTO milestone (project_id, id, name, position) VALUES (?, 'M1', 'Core', 0)", (pid,))
    for n, item in enumerate(("R-1", "R-2")):
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?,?,'M1',?,?,'x')", (pid, item, item, n))
        conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES (?,?,'x','draft')", (pid, item))
    gates = []
    for tid, item in (("T-1", "R-1"), ("T-2", "R-1"), ("T-3", "R-2")):
        add_task(conn, pid, tid, "spec", item)
        gates.append(raise_(conn, bus, pid, task_id=tid, payload={"item_id": item, "spec_path": "x"}).approval["id"])
    return gates


@pytest.mark.parametrize("person", ["decides another spec", "starts planning"])
@pytest.mark.parametrize("when", [0, 1, 2], ids=["before both", "between", "after both"])
@pytest.mark.parametrize("order", [("reject", "approve"), ("approve", "reject")], ids=" then ".join)
def test_the_hold_lasts_through_what_a_person_does_elsewhere(conn, bus, pid, order, when, person):  # noqa: F811
    first, second, other = two_specs(conn, bus, pid)

    def act():
        if person == "decides another spec":
            approvals.decide(conn, bus, pid, other, "approve", decider_kind="human", decider_id="po")
        else:
            audit.record(conn, pid, "started planning", "roadmap", "roadmap", {}, actor_id="po")
            conn.commit()

    steps = [lambda: lead(conn, bus, pid, first, order[0]), lambda: lead(conn, bus, pid, second, order[1])]
    steps.insert(when, act)
    for step in steps:
        step()

    assert [r[0] for r in conn.execute("SELECT status FROM task WHERE item_id = 'R-1'")] == ["spec", "spec"]
    assert conn.execute("SELECT status FROM spec WHERE item_id = 'R-1'").fetchone()[0] == "draft"
    assert approvals.sent_back_notes(conn, pid) == [("R-1", "too wide")]
