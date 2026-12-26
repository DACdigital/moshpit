"""The design gate of an autonomous project: the lead may reject twice, then the gate is the person's; a gate the lead
does not decide in time moves to the person."""

from datetime import datetime

import pytest

from moshpit import audit
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.lead import LeadAgent
from tests.autopilot_world import SWITCH, decide, design_gate, design_project
from tests.test_approvals import set_rules


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(SWITCH, True)


def rejected_twice(conn, bus):
    for v, note in ((1, "first note"), (2, "second note")):
        decide(conn, bus, design_gate(conn, bus, v), "reject", note)


def test_the_third_design_gate_after_two_lead_rejections_is_the_persons(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    third = design_gate(conn, bus, 3)
    assert third["mode"] == "human" and third["payload"]["lead_note"] == "second note"
    with pytest.raises(GateError) as e:
        decide(conn, bus, third, "approve")
    assert e.value.code == "HUMAN_ONLY"
    set_autonomy(conn, bus, "demo", "supervised", actor_id="alex")
    set_autonomy(conn, bus, "demo", "autonomous", actor_id="alex")
    assert approvals.get(conn, "demo", third["id"])["mode"] == "human"


def test_a_decision_of_a_person_starts_the_count_again(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    decide(conn, bus, design_gate(conn, bus, 3), "reject", "again", by="human")
    assert design_gate(conn, bus, 4)["mode"] == "lead"


def test_a_change_request_of_a_person_starts_the_count_again(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    audit.record(conn, "demo", "requested design changes", "design", "v3", actor_id="alex")
    conn.commit()
    assert design_gate(conn, bus, 3)["mode"] == "lead"


@pytest.mark.parametrize("rule,status", [("auto", "approved"), ("deny", None)])
def test_an_auto_or_deny_rule_stays_as_written_after_two_rejections(conn, repo, on, rule, status):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    set_rules(conn, "demo", ("phase", rule, None, None), autonomy="autonomous")
    gate = design_gate(conn, bus, 3)
    assert (gate and gate["status"]) == status


def test_a_lead_rule_of_a_supervised_project_stays_with_the_lead(conn, repo, on):
    bus = design_project(conn, repo, autonomy="supervised")
    set_rules(conn, "demo", ("phase", "lead", None, None), autonomy="supervised")
    rejected_twice(conn, bus)
    assert design_gate(conn, bus, 3)["mode"] == "lead"


def test_a_supervised_gate_keeps_the_count_for_a_switch_to_autonomous(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    set_autonomy(conn, bus, "demo", "supervised", actor_id="alex")
    third = design_gate(conn, bus, 3)
    assert third["payload"]["human_reason"] == "the lead rejected the design 2 times"
    set_autonomy(conn, bus, "demo", "autonomous", actor_id="alex")
    assert approvals.get(conn, "demo", third["id"])["mode"] == "human"


def test_lead_rejections_of_another_phase_gate_do_not_count(conn, repo, on):
    bus = design_project(conn, repo)
    conn.execute("UPDATE phase SET status = 'active' WHERE project_id = 'demo' AND id = 'discovery'")
    conn.commit()
    for note in ("first", "second"):
        gate = approvals.raise_gate(conn, bus, "demo", "phase", "Sign Discovery",
                                    payload={"phase_id": "discovery"}).approval
        conn.execute("UPDATE approval SET mode = 'lead' WHERE project_id = 'demo' AND id = ?", (gate["id"],))
        conn.commit()
        decide(conn, bus, gate, "reject", note)
        conn.execute("UPDATE phase SET status = 'active' WHERE project_id = 'demo' AND id = 'discovery'")
        conn.commit()
    assert design_gate(conn, bus, 1)["mode"] == "lead"


def test_a_change_request_in_another_project_does_not_start_the_count_again(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    audit.record(conn, "other", "requested design changes", "design", "v1", actor_id="alex")
    conn.commit()
    assert design_gate(conn, bus, 3)["mode"] == "human"


@pytest.mark.parametrize("switched,mode", [(True, "human"), (False, "lead")])
def test_a_design_gate_the_lead_left_alone_moves_to_the_person_only_when_switched_on(
        conn, repo, tmp_path, monkeypatch, switched, mode):
    monkeypatch.setattr(SWITCH, switched)
    bus = design_project(conn, repo)
    gate = design_gate(conn, bus, 1)
    at = datetime.fromisoformat(gate["created_at"]).timestamp()
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    lead = LeadAgent(lambda: None, path, bus, clock=lambda: at + 24 * 3600)
    lead.escalate_run_ended(dropped=True)  # a restart wakes the lead: the gate stays with it
    assert approvals.get(conn, "demo", gate["id"])["mode"] == "lead"
    lead.escalate_unanswered()
    assert approvals.get(conn, "demo", gate["id"])["mode"] == mode


def test_with_the_switch_off_the_third_design_gate_stays_with_the_lead(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, False)
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)
    third = design_gate(conn, bus, 3)
    assert third["mode"] == "lead" and "lead_note" not in third["payload"]


def test_the_discovery_gate_of_an_autonomous_project_has_the_same_timeout(conn, repo, on):
    bus = design_project(conn, repo)
    rejected_twice(conn, bus)  # of the design gate only
    conn.execute("UPDATE phase SET status = 'active' WHERE project_id = 'demo' AND id = 'discovery'")
    conn.commit()
    gate = approvals.raise_gate(conn, bus, "demo", "phase", "Sign Discovery", payload={"phase_id": "discovery"}).approval
    assert gate["mode"] == "lead"
    at = datetime.fromisoformat(gate["created_at"]).timestamp()
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    LeadAgent(lambda: None, path, bus, clock=lambda: at + 24 * 3600).escalate_unanswered()
    assert approvals.get(conn, "demo", gate["id"])["mode"] == "human"


def test_a_caller_cannot_set_the_count_of_lead_rejections(conn, repo, on):
    gate = design_gate(conn, design_project(conn, repo), 1, lead_rounds=5, lead_note="made up")
    assert gate["mode"] == "lead" and not {"lead_rounds", "lead_note"} & set(gate["payload"])


def test_only_a_rejection_of_the_lead_counts(conn, repo, on):
    bus = design_project(conn, repo)
    decide(conn, bus, design_gate(conn, bus, 1), "reject")
    second = design_gate(conn, bus, 2)
    approvals.decide(conn, bus, "demo", second["id"], "reject", decider_kind="mcp", decider_id="helper",
                     reason="asked to")
    assert design_gate(conn, bus, 3)["mode"] == "lead"


@pytest.mark.parametrize("autonomy,phase,mode", [("supervised", "design", "lead"), ("autonomous", "build", "human")])
def test_every_phase_gate_of_an_autonomous_project_has_the_timeout(conn, repo, on, autonomy, phase, mode):
    bus = design_project(conn, repo, autonomy=autonomy)
    set_rules(conn, "demo", ("phase", "lead", None, None), autonomy=autonomy)
    conn.execute("UPDATE phase SET status = 'active', exit_gate = 'phase' WHERE project_id = 'demo' AND id = ?",
                 (phase,))
    conn.commit()
    gate = approvals.raise_gate(conn, bus, "demo", "phase", "Sign", payload={"phase_id": phase}).approval
    at = datetime.fromisoformat(gate["created_at"]).timestamp()
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    LeadAgent(lambda: None, path, bus, clock=lambda: at + 24 * 3600).escalate_unanswered()
    assert approvals.get(conn, "demo", gate["id"])["mode"] == mode
