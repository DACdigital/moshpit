"""`advance` takes the Design steps of an autonomous project: it starts the designer, raises the design gate, and
stops trying after three failed tries."""

import asyncio
import json
import threading

import pytest

from moshpit.flow import autopilot
from moshpit.workers.base import AuthStatus
from tests.flow_env import MOCKUP, make_api
from tests.test_approvals import set_rules
from tests.waiting import hold_open


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        yield f


@pytest.fixture
def auto(flow, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    autonomous(flow)
    return flow


def autonomous(f):
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))


async def draws(client, text, tools):
    await tools.design_write("home", MOCKUP, "Home")


def advance(f):
    f.c.portal.call(autopilot.advance, f.c.app.state.flow, "demo")


def designers(f):
    return len(f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                     " WHERE r.project_id = 'demo' AND a.role_id = 'designer'"))


def gates(f):
    return f.sql("SELECT status FROM approval WHERE project_id = 'demo' AND gate = 'phase' AND"
                 " json_extract(payload, '$.phase_id') = 'design'")


def rows(f, action):
    return [(r["object_id"], json.loads(r["detail"])) for r in f.sql(
        "SELECT object_id, detail FROM audit_event WHERE object_type = 'autopilot' AND action = ? ORDER BY id", action)]


def idle(f):
    f.until(lambda: f.sql("SELECT status FROM agent WHERE role_id = 'designer'")[0]["status"] == "waiting", "idle")


def stop_designer(f):
    run = f.sql("SELECT id FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                " ORDER BY rowid DESC LIMIT 1")[0]["id"]
    f.ok(f.post(f"/runs/{run}/stop"), 202)


def failed_tries(f, n):
    with f.c.app.state.flow.conn() as c:
        for i in range(n):
            autopilot.try_failed(c, "demo", "design", f"A-03.{90 + i}", "the run failed")
        c.commit()


def told(f):
    return [t for _, t in f.script.calls if "stopped trying" in t]


def test_it_starts_the_designer_once(auto):
    f = auto
    advance(f)
    idle(f)
    advance(f)  # the live designer waits: no second run, and no failed try
    assert designers(f) == 1
    assert rows(f, "autopilot gave up") == []


def test_two_calls_at_once_start_one_designer(auto):
    f = auto
    flow = f.c.app.state.flow

    async def both():
        await asyncio.gather(autopilot.advance(flow, "demo"), autopilot.advance(flow, "demo"))

    f.c.portal.call(both)
    idle(f)
    assert designers(f) == 1


@pytest.mark.parametrize("path", ["design/start", "design/request-changes", "planning/start"])
def test_a_persons_step_waits_for_the_project_lock(auto, path):
    f = auto
    flow = f.c.app.state.flow
    release, held, out = threading.Event(), threading.Event(), []

    async def hold():
        async with autopilot.lock(flow, "demo"):
            held.set()
            await hold_open(release)

    f.c.portal.start_task_soon(hold)
    f.until(held.is_set, "lock held")
    t = threading.Thread(target=lambda: out.append(f.post(f"/{path}").status_code))
    t.start()
    t.join(0.5)
    waiting = t.is_alive()
    release.set()
    t.join()
    assert waiting and out


def test_a_finished_version_goes_to_the_design_gate_once(auto):
    f = auto
    f.script.on["designer"] = draws
    advance(f)
    idle(f)
    advance(f)
    advance(f)
    assert len(gates(f)) == 1
    assert designers(f) == 1


@pytest.mark.parametrize("hold", ["switch off", "supervised", "killed", "dispatch paused", "designer stopped",
                                  "rejected by a person"])
def test_nothing_is_started(auto, monkeypatch, hold):
    f = auto
    if hold == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    elif hold == "supervised":
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    elif hold == "killed":
        assert f.c.post("/v1/stop-all").status_code == 200
    elif hold == "dispatch paused":
        f.ok(f.post("/build/dispatcher/pause"))
    elif hold == "designer stopped":
        advance(f)
        idle(f)
        stop_designer(f)
    elif hold == "rejected by a person":
        f.script.on["designer"] = draws
        advance(f)
        idle(f)
        aid = f.ok(f.post("/design/approve"), 201)["approval"]["id"]
        f.ok(f.decide(aid, "reject", note="no"))
    before = designers(f)
    advance(f)
    assert designers(f) == before
    assert len(gates(f)) == (1 if hold == "rejected by a person" else 0)
    assert rows(f, "autopilot gave up") == []


def test_three_failed_tries_stop_it_and_tell_the_lead_once(auto):
    f = auto
    failed_tries(f, 3)
    advance(f)
    advance(f)
    assert designers(f) == 0
    assert rows(f, "autopilot gave up") == [("design", {"reason": "the run failed", "tries": 3})]
    f.until(lambda: told(f), "lead told")
    assert len(told(f)) == 1


def test_one_run_counts_as_one_failed_try(auto):
    f = auto
    with f.c.app.state.flow.conn() as c:
        for _ in range(3):
            autopilot.try_failed(c, "demo", "design", "A-03.9", "the run failed")
        c.commit()
    advance(f)
    assert designers(f) == 1


def test_a_persons_start_counts_the_tries_anew(auto):
    f = auto
    failed_tries(f, 3)
    advance(f)
    f.ok(f.post("/design/start"), 201)
    assert rows(f, "autopilot give-up cleared") == [("design", {})]
    with f.c.app.state.flow.conn() as c:
        assert autopilot.tries(c, "demo", "design") == 0


def test_a_run_that_fails_to_start_is_a_try(auto):
    f = auto
    mgr = f.c.app.state.runs

    async def refused(seat):
        return AuthStatus(False, None, "not logged in")

    mgr.auth_check, mgr.adapter.check = True, refused
    for _ in range(3):
        advance(f)
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))
        with f.c.app.state.flow.conn() as c:  # a failed seat login pauses the agent: free it for the next try
            c.execute("UPDATE agent SET status = 'idle' WHERE project_id = 'demo' AND role_id = 'designer'")
            c.commit()
    advance(f)
    assert designers(f) == 3
    assert [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")] == [("design", 3)]


def test_a_start_that_cannot_work_stops_at_once(auto):
    f = auto
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'designer'")
        c.commit()
    advance(f)
    advance(f)
    assert [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")] == [("design", 0)]


def test_a_gate_that_cannot_be_raised_stops_at_once(auto):
    f = auto
    f.script.on["designer"] = draws
    advance(f)
    idle(f)
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("phase", "deny", None, None), autonomy="autonomous")
    advance(f)
    advance(f)
    assert [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")] == [("design_gate", 0)]
    assert gates(f) == []
