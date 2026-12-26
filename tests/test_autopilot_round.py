"""The ways into the design gate that a project can get stuck or go wrong on."""

import threading
from pathlib import Path

import pytest

from tests.flow_env import MOCKUP
from tests.test_autopilot_advance import advance, auto, autonomous, designers, draws, flow, gates, rows  # noqa: F401
from tests.test_autopilot_architect import asked, finish, payload, sql_now, state
from tests.test_autopilot_next import reject_as_lead
from tests.waiting import hold_open


@pytest.fixture
def switched(flow, monkeypatch):
    """The flow is on, the project is not autonomous yet."""
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    return flow


def architect_notes(f):
    async def checks(client, text, tools):
        if "feasibility" in text:
            await tools.feasibility_write(1, "ok", "fine")

    f.script.on["architect"] = checks


def started_by_a_person(f, script):
    f.script.on["designer"] = script
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: state(f) == "waiting", "designer idle")


def test_a_finished_version_that_lost_its_screens_gives_up_once(auto):
    f = auto
    finish(f)
    repo = f.sql("SELECT repo_path FROM project WHERE id = 'demo'")[0]["repo_path"]
    (Path(repo) / ".moshpit/design/v1/screens.yaml").write_text("")
    for _ in range(3):
        advance(f)
    assert [(step, "no design version with screens" in d["reason"]) for step, d in rows(f, "autopilot gave up")] == [
        ("design_gate", True)]
    assert gates(f) == [] and asked(f) == []


def test_the_gate_is_raised_when_the_architects_turn_ends(auto):
    f = auto
    architect_notes(f)
    finish(f)
    advance(f)
    f.until(lambda: gates(f), "the gate, with no other call")
    assert payload(f)["feasibility"]["notes"] == "fine"


def test_the_next_version_starts_when_an_idle_designer_run_is_open(switched):
    f = switched
    architect_notes(f)
    started_by_a_person(f, draws)
    autonomous(f)
    advance(f)
    f.until(lambda: gates(f), "gate")
    assert state(f) == "waiting"  # nobody stopped the run: its turn ended before the switch
    reject_as_lead(f, "no")
    advance(f)
    f.until(lambda: f.sql("SELECT 1 FROM design_version WHERE version = 2") and state(f) == "stopped", "v2 drawn")
    assert designers(f) == 2 and rows(f, "autopilot gave up") == []
    old = f.sql("SELECT status FROM run WHERE agent_id = 'A-03' ORDER BY rowid LIMIT 1")[0]["status"]
    assert old == "interrupted"  # moshpit ended it, not the wait for a run that does not end
    assert f.sql("SELECT 1 FROM run r JOIN agent a ON a.id = r.agent_id AND a.project_id = r.project_id"
                 " WHERE a.role_id = 'designer' AND r.ended_at IS NULL") == []
    row = f.sql("SELECT actor_type, actor_id FROM audit_event WHERE action = 'started design version'")[0]
    assert (row["actor_type"], row["actor_id"]) == ("moshpit", "moshpit")


def test_the_switch_to_autonomous_keeps_the_note_for_the_same_screens(switched):
    f = switched
    f.c.app.state.flow.feasibility_delay_s = 0
    architect_notes(f)
    started_by_a_person(f, draws)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote feasibility'"), "note")
    sql_now(f, "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
               " detail, created_at) VALUES ('late', 'demo', '2999-01-01T00:00:00Z', 'moshpit', 'moshpit',"
               " 'design version finished', 'design', 'v1', '{}', '2999-01-01T00:00:00Z')")  # finished long after the note
    autonomous(f)
    advance(f)
    f.until(lambda: gates(f), "gate")
    assert payload(f)["feasibility"]["notes"] == "fine" and len(asked(f)) == 1


def test_a_saved_screen_starts_no_timer_in_the_flow(auto):
    f = auto
    f.c.app.state.flow.feasibility_delay_s = 0
    finish(f)
    f.until(lambda: not f.c.app.state.flow.background, "nothing left to run")  # a timer would be here
    assert asked(f) == []


@pytest.mark.parametrize("on", [True, False])
def test_a_request_to_a_busy_architect_is_made_again_when_it_is_free(flow, monkeypatch, on):
    f = flow
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", on)
    f.c.app.state.flow.feasibility_delay_s = 0
    sql_now(f, "UPDATE project SET max_parallel_agents = 2 WHERE id = 'demo'")  # with the lead: the architect's start is queued
    first, second = threading.Event(), threading.Event()

    async def two_screens(client, text, tools):
        await draws(client, text, tools)
        await hold_open(first)
        await tools.design_write("about", MOCKUP, "About")
        await hold_open(second)

    f.script.on["designer"] = two_screens
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: len(asked(f)) == 1, "asked, the start is queued")
    first.set()
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup' AND object_id = 'v1/about'"), "saved")
    assert len(asked(f)) == 1
    second.set()
    f.until(lambda: state(f) == "waiting", "designer idle")
    run = f.sql("SELECT id FROM run ORDER BY rowid DESC LIMIT 1")[0]["id"]
    f.ok(f.post(f"/runs/{run}/stop"), 202)  # its slot goes to the architect
    f.until(lambda: len(asked(f)) == 2, "asked again")
    f.until(lambda: not f.c.app.state.flow.background and state(f, "architect") == "waiting",
            "and no more after the architect's turn")
    assert len(asked(f)) == 2


def test_a_request_that_went_out_is_not_made_again(flow):
    f = flow
    f.c.app.state.flow.feasibility_delay_s = 0
    architect_notes(f)
    started_by_a_person(f, draws)
    f.until(lambda: not f.c.app.state.flow.background, "quiet after the architect's turn")
    assert len(asked(f)) == 1


def test_a_step_that_fails_at_the_wake_up_is_logged(auto, caplog):
    f = auto
    architect_notes(f)
    finish(f)
    sql_now(f, "CREATE TRIGGER no_gate BEFORE INSERT ON approval BEGIN SELECT RAISE(ABORT, 'no'); END")
    advance(f)
    f.until(lambda: "the next step of demo failed" in caplog.text, "logged")


def test_a_lost_request_for_an_older_version_is_dropped(flow):
    f = flow
    f.c.app.state.flow.feasibility_delay_s = 0
    sql_now(f, "UPDATE project SET max_parallel_agents = 2 WHERE id = 'demo'")  # with the lead: the architect is queued
    first, second = threading.Event(), threading.Event()

    async def two_screens(client, text, tools):
        await draws(client, text, tools)
        await hold_open(first)
        await tools.design_write("about", MOCKUP, "About")
        await hold_open(second)

    f.script.on["designer"] = two_screens
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: len(asked(f)) == 1, "asked, the start is queued")
    first.set()
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup' AND object_id = 'v1/about'"), "saved")
    second.set()
    f.until(lambda: state(f) == "waiting", "designer idle")
    sql_now(f, "INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', 2, '2026-01-01')")
    run = f.sql("SELECT id FROM run ORDER BY rowid DESC LIMIT 1")[0]["id"]
    f.ok(f.post(f"/runs/{run}/stop"), 202)
    f.until(lambda: state(f, "architect") == "waiting" and not f.c.app.state.flow.background, "the architect's turn over")
    assert len(asked(f)) == 1
