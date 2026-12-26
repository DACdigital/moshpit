"""What stays a person's in an autonomous project, where the mobile check mark alone is lifted to the lead: the design
gate after the lead's rejections, a mobile checked merge that also changes dependencies, a proposal the lead passed on."""

import pytest

from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.autopilot_world import SWITCH, decide, design_gate, design_project

PROPOSAL = {"kind": "change", "title": "Sort the list by date", "why": "It is easier to read.", "effect_goal": "better",
            "effect_cost": "the same", "effect_risk": "low", "changes": "Sort by date in the list.",
            "confidence": "high", "cost_change": "same", "touches": []}


def _lead(conn):
    return conn.execute("SELECT a.id FROM agent a JOIN project p ON p.id = a.project_id AND p.lead_role = a.role_id"
                        " WHERE a.project_id = 'demo'").fetchone()[0]


def _is_the_persons(conn, bus, aid):
    """The lead is refused, and no switch of the autonomy gives the gate to it."""
    set_autonomy(conn, bus, "demo", "supervised", actor_id="alex")
    set_autonomy(conn, bus, "demo", "autonomous", actor_id="alex")
    assert approvals.get(conn, "demo", aid)["mode"] == "human"
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, "demo", aid, "approve", decider_kind="lead", decider_id=_lead(conn), note="ok")
    assert e.value.code == "HUMAN_ONLY"


def test_the_third_design_gate_after_two_lead_rejections_goes_to_the_person(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, True)
    bus = design_project(conn, repo)
    for version in (1, 2):
        decide(conn, bus, design_gate(conn, bus, version), "reject", "not yet")
    third = design_gate(conn, bus, 3)
    assert third["mode"] == "human"
    _is_the_persons(conn, bus, third["id"])


def test_a_mobile_checked_merge_that_changes_dependencies_goes_to_the_person(conn, repo):
    bus = design_project(conn, repo)
    gate = approvals.raise_gate(conn, bus, "demo", "merge", "Merge it",
                                payload={"mobile_checked": True, "dependency_files": ["package.json"]}).approval
    assert gate["mode"] == "human"
    _is_the_persons(conn, bus, gate["id"])


def test_a_proposal_the_lead_passed_on_goes_to_the_person(conn, repo):
    bus = design_project(conn, repo)
    gate = approvals.raise_gate(conn, bus, "demo", "proposal", "Change: sort", role="advisor",
                                payload=PROPOSAL).approval
    assert gate["mode"] == "lead"
    approvals.decide(conn, bus, "demo", gate["id"], "approve", decider_kind="lead", decider_id=_lead(conn),
                     note="fine", inside_scope=False, to_person=True)
    _is_the_persons(conn, bus, gate["id"])
