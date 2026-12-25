"""The design gate of an autonomous project: the lead may reject twice, then the gate is the person's; a gate the lead
does not decide in time moves to the person."""

from datetime import datetime

import pytest

from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.lead import LeadAgent
from tests.autopilot_world import SWITCH, decide, design_gate, design_project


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
