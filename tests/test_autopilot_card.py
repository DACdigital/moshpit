"""The home card of an autonomous project: why moshpit gave up, else who has the step."""

import pytest

from moshpit import audit
from moshpit.flow import next_action
from tests.autopilot_world import SWITCH, design_gate, design_project, screen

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


@pytest.mark.parametrize("step", ["design", "design_gate"])
def test_the_card_shows_why_moshpit_gave_up_until_that_is_cleared(conn, bus, step):
    gave_up(conn, step)
    out = card(conn)
    assert out["action"]["kind"] == "gave_up" and "failed 3 times" in out["action"]["detail"]
    assert out["waiting_on"] == "you"
    gave_up(conn, step, "autopilot give-up cleared")
    assert card(conn)["action"]["kind"] != "gave_up"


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


def test_with_the_switch_off_an_autonomous_project_gets_the_card_of_today(conn, repo, monkeypatch):
    monkeypatch.setattr(SWITCH, False)
    design_project(conn, repo)
    gave_up(conn, "design")
    assert card(conn)["action"]["kind"] == "start_design"
