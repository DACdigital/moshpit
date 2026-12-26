"""Before the design gate the autonomous flow asks the architect once, and the gate says why there is no note."""

import json
import threading

import pytest

from tests.test_autopilot_advance import advance, auto, draws, flow, gates  # noqa: F401
from tests.waiting import hold_open


def payload(f):
    return json.loads(f.sql("SELECT payload FROM approval WHERE project_id = 'demo' AND status = 'open'")[0]["payload"])


def asked(f):
    return f.sql("SELECT 1 FROM audit_event WHERE action = 'asked for feasibility'")


def state(f, role="designer"):
    return f.sql("SELECT status FROM agent WHERE project_id = 'demo' AND role_id = ?", role)[0]["status"]


def finish(f):
    f.script.on["designer"] = draws
    advance(f)
    f.until(lambda: state(f) == "stopped", "moshpit stopped the designer")


def sql_now(f, *statements):
    with f.c.app.state.flow.conn() as c:
        for s in statements:
            c.execute(s)
        c.commit()


def architect_over(f):
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "architect"), "architect over")


def test_the_architect_is_asked_once_and_the_gate_waits_for_the_note(auto):
    f = auto
    release = threading.Event()

    async def checks(client, text, tools):
        if "feasibility" in text:
            await hold_open(release)
            await tools.feasibility_write(1, "ok", "fine")

    f.script.on["architect"] = checks
    finish(f)
    assert asked(f) == []  # no timer after a saved screen
    advance(f)
    advance(f)
    assert len(asked(f)) == 1 and gates(f) == []
    release.set()
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote feasibility'"), "note")
    f.until(lambda: state(f, "architect") == "waiting", "architect idle")
    advance(f)
    assert payload(f)["feasibility"]["notes"] == "fine" and "feasibility_missing" not in payload(f)


@pytest.mark.parametrize("why", ["ended without a note", "missing", "stopped", "refused", "older than the version"])
def test_the_gate_says_why_there_is_no_note(auto, why):
    f = auto
    mgr = f.c.app.state.runs
    finish(f)
    for project, run in [k for k, lv in list(mgr.live.items()) if lv.role_id == "architect"]:
        f.ok(f.post(f"/runs/{run}/stop"), 202)
        f.until(lambda: (project, run) not in mgr.live, "architect gone")
    sql_now(f, "DELETE FROM stop_work")
    architect = " WHERE project_id = 'demo' AND role_id = 'architect'"
    if why == "missing":
        sql_now(f, "UPDATE agent SET def_status = 'retired'" + architect)
    elif why == "stopped":
        sql_now(f, "INSERT INTO stop_work (project_id, work, stopped_at) SELECT 'demo', id, '2026-01-01' FROM agent"
                   + architect)
    elif why == "older than the version":
        sql_now(f, "UPDATE design_version SET feasibility = '{\"verdict\": \"ok\", \"notes\": \"old\", \"ts\": \"2000\"}'"
                   " WHERE project_id = 'demo'")
    elif why == "refused":
        sql_now(f, "CREATE TRIGGER no_architect BEFORE INSERT ON run WHEN NEW.agent_id IN (SELECT id FROM agent"
                   " WHERE role_id = 'architect') BEGIN SELECT RAISE(ABORT, 'no'); END")
    advance(f)
    architect_over(f)
    advance(f)
    assert payload(f)["feasibility_missing"] == ("ended without a note" if why == "older than the version" else why)
    assert not payload(f).get("feasibility")


def test_in_normal_mode_the_gate_says_nothing_about_a_missing_note(auto):
    f = auto
    finish(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    f.ok(f.post("/design/approve"), 201)
    assert "feasibility_missing" not in payload(f)
