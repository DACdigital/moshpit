"""The home card of an autonomous project: why moshpit gave up, else who has the step."""

import pytest

from moshpit import audit
from moshpit.flow import next_action
from moshpit.gates import approvals
from tests.autopilot_world import SWITCH, decide, design_gate, design_project, screen
from tests.test_approvals import set_rules
from tests import task_helpers as tasks

OFFERS = {"start_design", "review_design", "plan"}


def gave_up(conn, step, action="autopilot gave up", reason="the designer failed 3 times"):
    detail = {"reason": reason, "tries": 3} if action == "autopilot gave up" else {}
    audit.record(conn, "demo", action, "autopilot", step, detail, actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def card(conn):
    return next_action.compute(conn, "demo")


@pytest.fixture
def bus(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, True)
    return design_project(conn, repo)


@pytest.mark.parametrize("phase,step", [("discovery", "discovery_gate"), ("design", "design"),
                                        ("design", "design_gate"), ("build", "planning")])
def test_the_card_shows_why_moshpit_gave_up_until_that_is_cleared(conn, bus, phase, step):
    conn.execute("UPDATE project SET current_phase = ? WHERE id = 'demo'", (phase,))
    conn.commit()
    gave_up(conn, step)
    out = card(conn)
    assert out["action"]["title"] == "moshpit stopped trying" and "failed 3 times" in out["action"]["detail"]
    assert out["waiting_on"] == "you"
    assert out["action"].get("replan", False) == (step == "planning")  # the one give-up with a button of its own
    gave_up(conn, step, "autopilot give-up cleared")
    assert card(conn)["action"]["title"] != "moshpit stopped trying"


def test_a_design_step_moshpit_has_is_not_offered_to_the_person(conn, repo, bus):
    out = card(conn)
    assert out["action"]["kind"] not in OFFERS and out["waiting_on"] == "agents"
    screen(repo, 1)
    conn.execute("INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', 1, '2024-01-01')")
    conn.commit()
    assert card(conn)["action"]["kind"] not in OFFERS


def test_planning_moshpit_has_is_not_offered_to_the_person(conn, bus, monkeypatch):
    monkeypatch.setattr("moshpit.flow.buildstart.setup_text", lambda c, pid: None)  # Build can check its work
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.commit()
    assert card(conn)["action"]["kind"] != "plan"


def test_a_design_gate_with_the_lead_says_the_lead_is_deciding(conn, bus):
    design_gate(conn, bus, 1)
    out = card(conn)
    assert out["action"]["title"] == "The lead is deciding" and out["waiting_on"] == "agents"


@pytest.mark.parametrize("by,outcome,offered", [("human", "reject", True), ("lead", "reject", False),
                                                ("lead", "approve", True)])
def test_the_design_is_offered_to_the_person_once_a_person_is_in_charge(conn, repo, bus, by, outcome, offered):
    screen(repo, 1)
    conn.execute("INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', 1, '2024-01-01')")
    conn.commit()
    decide(conn, bus, design_gate(conn, bus, 1), outcome, by=by)
    conn.execute("UPDATE phase SET status = 'active' WHERE project_id = 'demo' AND id = 'design'")
    conn.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
    conn.commit()
    assert (card(conn)["action"]["kind"] == "review_design") is offered


def test_a_supervised_project_keeps_its_card(conn, repo, bus):
    conn.execute("UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")
    conn.commit()
    gave_up(conn, "design")
    assert card(conn)["action"]["kind"] == "start_design"


def test_another_gate_with_the_lead_is_not_the_design_gate(conn, bus):
    set_rules(conn, "demo", ("spec", "lead", None, None), autonomy="autonomous")
    assert approvals.raise_gate(conn, bus, "demo", "spec", "A spec").approval["mode"] == "lead"
    assert card(conn)["action"]["title"] == "moshpit goes on"


def test_after_planning_was_given_up_the_card_is_about_the_tasks_again(conn, bus, monkeypatch):
    monkeypatch.setattr("moshpit.flow.buildstart.setup_text", lambda c, pid: None)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    gave_up(conn, "planning", reason="the planner failed 3 times")
    tasks.create_task(conn, "demo", "A task", actor_id="alex")
    conn.execute("UPDATE task SET status = 'ready' WHERE project_id = 'demo'")
    conn.commit()
    assert card(conn)["action"]["kind"] == "dispatch"


def test_a_roadmap_without_tasks_keeps_the_planning_give_up(conn, bus, monkeypatch):
    monkeypatch.setattr("moshpit.flow.buildstart.setup_text", lambda c, pid: None)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    gave_up(conn, "planning")
    conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                 " VALUES ('demo', 'I-1', 'M-1', 'An item', 1, 'spec.md')")
    conn.commit()
    assert card(conn)["action"]["title"] == "moshpit stopped trying"


def version(conn, repo, n):
    screen(repo, n)
    conn.execute("INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', ?, '2024-01-01')", (n,))
    conn.commit()


def test_only_the_gate_of_the_latest_version_counts(conn, repo, bus):
    version(conn, repo, 1)
    decide(conn, bus, design_gate(conn, bus, 1), "reject", by="human")
    version(conn, repo, 2)
    assert card(conn)["action"]["title"] == "moshpit goes on"


def test_the_newest_gate_of_a_version_counts(conn, repo, bus):
    version(conn, repo, 1)
    decide(conn, bus, design_gate(conn, bus, 1), "reject")
    decide(conn, bus, design_gate(conn, bus, 1), "reject", by="human")
    assert card(conn)["action"]["kind"] == "review_design"


@pytest.mark.parametrize("gate,kind", [("phase", "sign"), ("spec", "approve")])
def test_what_waits_for_the_person_comes_before_a_give_up(conn, bus, gate, kind):
    set_rules(conn, "demo", (gate, "human", None, None), autonomy="autonomous")
    conn.execute("UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")  # raised for the person
    approvals.raise_gate(conn, bus, "demo", gate, "Yours", payload={"phase_id": "design"} if gate == "phase" else {})
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    gave_up(conn, "design")
    assert card(conn)["action"]["kind"] == kind


def test_the_gate_of_another_phase_is_not_the_leads_step_here(conn, bus):
    design_gate(conn, bus, 1)
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = 'demo'")
    conn.commit()
    assert card(conn)["action"]["title"] != "The lead is deciding"


def test_with_the_switch_off_an_autonomous_project_gets_the_card_of_today(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, False)
    design_project(conn, repo)
    gave_up(conn, "design")
    assert card(conn)["action"]["kind"] == "start_design"
