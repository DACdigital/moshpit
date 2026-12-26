"""`advance` takes the Design steps of an autonomous project: it starts the designer, raises the design gate, and
stops trying after three failed tries."""

import asyncio
import json
import threading

import pytest

from moshpit import stops
from moshpit.flow import autopilot, design
from moshpit.gates import approvals
from moshpit.workers.base import AuthStatus
from tests.fakes import result_msg
from tests.flow_env import MOCKUP, make_api
from tests.test_approvals import LEAD, set_rules
from tests.waiting import hold_open


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        yield f


@pytest.fixture
def goes_on(flow, monkeypatch):
    """The autonomous flow is on: the next step follows by itself."""
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    autonomous(flow)
    return flow


@pytest.fixture
def auto(flow, monkeypatch):
    """The same with its callers off: nothing takes a step but the test, which calls `advance` for each one."""
    async def nobody_calls():
        pass
    flow.c.app.state.flow.go_on = nobody_calls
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
    """The designer's turn is over: the run waits, or moshpit has stopped it."""
    f.until(lambda: f.sql("SELECT status FROM agent WHERE role_id = 'designer'")[0]["status"] in ("waiting", "stopped")
            and not f.c.app.state.runs.role_busy("demo", "designer"), "idle")


def busy_designer(f):
    """The designer's turns stay open until the returned event is set."""
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["designer"] = held
    return release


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
    release = busy_designer(f)
    advance(f)
    advance(f)  # the designer is at work: no second run
    assert designers(f) == 1
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'started design'") == []  # not a person's start
    release.set()


def test_a_run_a_person_cut_is_left_to_them(auto):
    f = auto
    release = busy_designer(f)
    advance(f)
    run = f.c.app.state.flow.live_run("demo", "designer")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    release.set()
    idle(f)
    advance(f)
    assert designers(f) == 1
    assert rows(f, "autopilot gave up") == []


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
        f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    elif hold == "designer stopped":
        busy_designer(f)
        advance(f)
        stop_designer(f)
        idle(f)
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
    release = busy_designer(f)
    f.ok(f.post("/design/start"), 201)
    assert rows(f, "autopilot give-up cleared") == [("design", {})]
    with f.c.app.state.flow.conn() as c:
        assert autopilot.tries(c, "demo", "design") == 0
    release.set()


def test_a_run_that_fails_to_start_is_a_try(auto):
    f = auto
    mgr = f.c.app.state.runs

    async def refused(seat):
        return AuthStatus(False, None, "not logged in")

    mgr.auth_check, mgr.adapter.check = True, refused
    for _ in range(4):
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


def status(f, step):
    with f.c.app.state.flow.conn() as c:
        return autopilot.held(c, "demo", step)


@pytest.mark.parametrize("gate, decider, held", [
    ("open", None, False), ("rejected", "lead", False), ("rejected", "human", True), ("withdrawn", None, True),
    ("reversed", "lead", True), ("approved", "lead", True), ("phase reopened", None, True)])
def test_who_holds_the_design_steps(auto, gate, decider, held):
    f = auto
    finished(f)
    advance(f)
    with f.c.app.state.flow.conn() as c:
        if gate == "phase reopened":
            c.execute("UPDATE phase SET status = 'reopened' WHERE project_id = 'demo' AND id = 'design'")
        else:
            c.execute("UPDATE approval SET status = ?, decider_kind = ? WHERE project_id = 'demo' AND gate = 'phase'"
                      " AND json_extract(payload, '$.phase_id') = 'design'", (gate, decider))
        c.commit()
    assert bool(status(f, "design")) == bool(status(f, "design_gate")) == held


def test_a_kill_holds_a_project_with_no_designer_agent(auto):
    f = auto
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'designer'")
        c.commit()
    assert f.c.post("/v1/stop-all").status_code == 200
    advance(f)
    assert rows(f, "autopilot gave up") == []


def test_a_call_inside_a_persons_request_is_not_the_persons_start(auto):
    f = auto
    flow = f.c.app.state.flow

    async def inside():
        with stops.by_person():
            await autopilot.advance(flow, "demo")

    f.c.portal.call(inside)
    assert designers(f) == 1
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'started design'") == []


def test_no_gate_while_the_designer_works_on_a_finished_version(auto):
    f = auto
    finished(f)
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer", or_idle=True), "first run over")
    release = busy_designer(f)
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'designer'")[0]["id"]
    f.c.portal.call(f.c.app.state.runs.start_phase_run, "demo", agent, "bigger")
    try:
        advance(f)
        assert gates(f) == []
    finally:
        release.set()


def test_nothing_happens_while_the_server_stops(auto):
    f = auto
    f.c.portal.call(f.c.app.state.runs.stop_all)
    advance(f)
    assert designers(f) == 0
    assert rows(f, "autopilot gave up") == []


def test_the_reason_is_one_short_line_without_the_home_folder(auto, tmp_path, monkeypatch):
    f = auto
    monkeypatch.setenv("HOME", str(tmp_path))
    with f.c.app.state.flow.conn() as c:
        for i in range(3):
            autopilot.try_failed(c, "demo", "design", f"A-03.{i}", f"broke\nin {tmp_path}/x " + "y" * 400)
        c.commit()
    advance(f)
    reason = rows(f, "autopilot gave up")[0][1]["reason"]
    assert reason.startswith("broke in ~/x ") and len(reason) == 300


def test_a_persons_change_request_counts_the_tries_anew(auto):
    f = auto
    f.script.on["designer"] = draws
    advance(f)
    idle(f)
    failed_tries(f, 3)
    f.ok(f.post("/design/request-changes", {"note": "bigger"}), 201)
    with f.c.app.state.flow.conn() as c:
        assert autopilot.tries(c, "demo", "design") == 0


def test_a_persons_approve_clears_a_gate_give_up(auto):
    f = auto
    finished(f)
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("phase", "deny", None, None), autonomy="autonomous")
    advance(f)
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("phase", "human", None, None), autonomy="autonomous")
    f.ok(f.post("/design/approve"), 201)
    assert rows(f, "autopilot give-up cleared") == [("design_gate", {})]


def finished(f):
    f.script.on["designer"] = draws
    advance(f)
    idle(f)
    with f.c.app.state.flow.conn() as c:  # the architect's note is in: one advance raises the gate
        design.write_feasibility(c, None, f.c.app.state.flow.project(c, "demo"), 1, "ok", "fine", actor_id="A-02")


@pytest.mark.parametrize("hold", ["killed", "dispatch paused"])
def test_no_gate_for_a_finished_version_while_starts_are_held(auto, hold):
    f = auto
    finished(f)
    if hold == "killed":
        assert f.c.post("/v1/stop-all").status_code == 200
    else:
        f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    advance(f)
    assert gates(f) == []


def test_a_gate_the_lead_rejected_is_not_raised_again_as_it_is(auto):
    f = auto
    finished(f)
    advance(f)
    with f.c.app.state.flow.conn() as c:
        aid = c.execute("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'").fetchone()["id"]
        approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", decider_kind="lead", decider_id=LEAD,
                         note="tighten the spacing")
        c.commit()
    advance(f)
    assert [g["status"] for g in gates(f)] == ["rejected"]


def test_it_waits_for_the_project_lock(auto):
    f = auto
    flow = f.c.app.state.flow

    async def both():
        async with autopilot.lock(flow, "demo"):
            step = asyncio.create_task(autopilot.advance(flow, "demo"))
            done, _ = await asyncio.wait({step}, timeout=0.5)
            early = bool(done)
        await step
        return early

    assert f.c.portal.call(both) is False
    assert designers(f) == 1


def test_a_project_past_design_gets_no_design_give_up(auto):
    f = auto
    failed_tries(f, 3)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
        c.commit()
    advance(f)
    assert rows(f, "autopilot gave up") == []


def test_a_design_phase_without_a_gate_stops_at_once(auto):
    f = auto
    finished(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE phase SET exit_gate = 'none' WHERE project_id = 'demo' AND id = 'design'")
        c.commit()
    advance(f)
    assert [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")] == [("design_gate", 0)]


def test_a_lead_that_does_not_take_the_notice_leaves_a_row(auto):
    f = auto
    mgr = f.c.app.state.runs
    assert mgr.lead_runs("demo")  # the lead of Discovery is still up
    f.until(lambda: not mgr.live[mgr.lead_runs("demo")[0]].turn_active, "lead idle")
    mgr.seats.setdefault("default", {"windows": {}})["paused_until"] = 4_000_000_000
    f.c.app.state.flow.max_tries = 3
    failed_tries(f, 3)
    advance(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'autopilot notice failed'"), "row")
    assert told(f) == []


def unfinished(f):
    """The designer saved a screen but never finished."""
    script = f.sdk.behavior

    async def crashes(client, text):
        async for m in script(client, text):
            yield result_msg(subtype="error_during_execution", is_error=True) if type(m).__name__ == "ResultMessage" else m

    f.sdk.behavior = crashes
    finished(f)


def unfinished_give_up(f):
    """The same three times, and moshpit gave up."""
    unfinished(f)
    failed_tries(f, 3)
    advance(f)
    assert [s for s, _ in rows(f, "autopilot gave up")] == ["design"]


def test_a_persons_approve_clears_a_design_give_up(auto):
    f = auto
    unfinished_give_up(f)
    f.ok(f.post("/design/approve"), 201)
    assert rows(f, "autopilot give-up cleared") == [("design", {})]


def refuse_the_gate(f, mode="deny"):
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("phase", mode, None, None), autonomy="autonomous")


def test_a_refused_approve_clears_nothing_and_the_lead_is_told_once(auto):
    f = auto
    finished(f)
    refuse_the_gate(f)
    advance(f)
    assert f.ok(f.post("/design/approve"), 201)["outcome"] == "denied"
    advance(f)
    assert len(rows(f, "autopilot gave up")) == 1
    assert rows(f, "autopilot give-up cleared") == []
    f.until(lambda: told(f), "lead told")
    assert len(told(f)) == 1
    assert "approve the design or ask for changes" in told(f)[0]


@pytest.mark.parametrize("then", ["the gate is open", "the lead rejects"])
def test_after_a_persons_approve_it_does_not_give_up_again(auto, then):
    f = auto
    unfinished_give_up(f)
    f.until(lambda: told(f), "lead told")
    f.ok(f.post("/design/approve"), 201)
    if then == "the lead rejects":
        with f.c.app.state.flow.conn() as c:
            aid = c.execute("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'").fetchone()["id"]
            approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", decider_kind="lead", decider_id=LEAD,
                             note="tighten the spacing")
            c.commit()
    advance(f)
    assert len(rows(f, "autopilot gave up")) == 1
    assert len(told(f)) == 1


def test_an_approve_before_it_gave_up_is_not_followed_by_a_give_up(auto):
    f = auto
    unfinished(f)
    failed_tries(f, 3)
    f.ok(f.post("/design/approve"), 201)
    advance(f)
    assert rows(f, "autopilot gave up") == []
