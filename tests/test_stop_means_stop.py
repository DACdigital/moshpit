"""A stop (Kill the amps, or stopping the lead run) holds until a person starts the lead again: no lead restart, no
approval starts one, a queued start is dropped, and it survives a server restart. Real gate engine and run manager,
fake SDK."""

import asyncio
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit import db, stops
from moshpit.api import create_app
from moshpit.flow import retry
from moshpit.flow import start_queue
from moshpit.flow.service import FlowService
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.lead import STOPPING_WAIT_S
from moshpit.runs.manager import HANDOFF_PROMPT, RunError, RunManager
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import AuthStatus
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_control_mcp import Mcp, mc  # noqa: F401  (mc is a fixture)
from tests.test_lead import env, lead_agent, tools_of  # noqa: F401  (env is a fixture)
from tests.test_runs import hang_behavior
from tests.test_lead_run_ended import WITH_HUMAN, ask, autonomous, state

LEAD_RUN = "A-01.1"


def crash_then_hang(env):
    """The first lead crashes; any later one stays in its turn. Returns the count of starts seen by the SDK."""
    seen = {"n": 0}

    async def behavior(client, text):
        seen["n"] += 1
        yield init_msg()
        if seen["n"] == 1:
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    env.sdk.behavior = behavior
    return seen


def hang(env):
    async def behavior(client, text):
        yield init_msg()
        await asyncio.Event().wait()

    env.sdk.behavior = behavior


def wire(env, backoff: float = 0.0, **kw):
    lead = lead_agent(env, auto_start=True, **kw)
    lead.restart_base_s = backoff
    env.mgr.lead_exit_hook = lead.on_lead_exit
    return lead


def lead_runs_in_db(env) -> list:
    return [r["id"] for r in env.q("SELECT id FROM run WHERE agent_id = 'A-01' ORDER BY rowid")]


def audited(env, action: str) -> bool:
    return bool(env.q("SELECT 1 FROM audit_event WHERE action = ?", action))


def test_kill_during_the_restart_backoff_starts_no_lead(env):  # noqa: F811
    crash_then_hang(env)

    async def go():
        lead = wire(env, backoff=0.5)
        await lead.ensure("demo")
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "failed")  # the hook now waits out the backoff
        await env.mgr.kill_all()
        await env.until(lambda: audited(env, "did not restart lead"))

    asyncio.run(go())
    assert lead_runs_in_db(env) == [LEAD_RUN]


def test_a_stopped_lead_is_not_restarted_by_an_approval(env):  # noqa: F811
    hang(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        await env.mgr.stop("demo", LEAD_RUN)
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "interrupted")
        try:
            await lead.on_lead_approval("demo", "AP-1")
        except RunError as e:
            assert e.code == "START_STOPPED"

    asyncio.run(go())
    assert lead_runs_in_db(env) == [LEAD_RUN]


def test_a_human_start_after_a_kill_works_and_lifts_the_stop(env):  # noqa: F811
    hang(env)

    async def go():
        lead = wire(env)
        await env.mgr.kill_all()
        first, started = await lead.ensure("demo", manual=True)
        assert started
        await env.settle()
        assert env.mgr.stopped_line("demo") is None
        await env.mgr.stop_all()  # server shutdown, not a human stop

    asyncio.run(go())
    assert lead_runs_in_db(env) == [LEAD_RUN]


def test_a_stop_survives_a_server_restart(env):  # noqa: F811
    hang(env)

    async def go():
        await env.mgr.kill_all()
        old = env.mgr  # the server went down and came back on the same database
        env.mgr = RunManager(env.db_path, env.bus, old.adapter, old.gate, old.data_dir)
        env.mgr.recover()
        try:
            await wire(env).ensure("demo")
        except RunError as e:
            return e
        return None

    err = asyncio.run(go())
    assert err is not None and err.code == "START_STOPPED" and "Nothing starts until you start the lead" in err.message
    assert lead_runs_in_db(env) == []


def test_kill_while_a_lead_start_is_in_flight_starts_nothing(env):  # noqa: F811
    hang(env)

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check = True
        env.mgr.adapter.check = check
        start = asyncio.create_task(wire(env).ensure("demo", manual=True))
        await entered.wait()
        await env.mgr.kill_all()
        release.set()
        try:
            await start
        except RunError as e:
            return e.code

    assert asyncio.run(go()) == "START_STOPPED"
    assert lead_runs_in_db(env) == []


def test_kill_drops_queued_starts_and_parked_ones(env):  # noqa: F811
    hang(env)
    t1, t2 = env.task("one", "ready"), env.task("two", "ready")
    env.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
    env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, queued_at)"
                     " VALUES ('demo', ?, 'review', 'reviewer', '2026-01-01T00:00:00+00:00')", (t2,))
    env.conn.commit()

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.mgr.start_run("demo", "A-06", t2)  # over the limit: queued
        assert env.mgr.queued("demo")
        await env.mgr.kill_all()
        await env.settle()

    asyncio.run(go())
    assert env.mgr.queued("demo") == []
    assert env.q("SELECT * FROM start_queue") == []
    assert audited(env, "dropped queued start")


def test_the_api_says_the_project_is_stopped_until_the_human_starts_the_lead(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    hang(e)
    app = create_app(e.db_path)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, False  # no real Claude behind the app
    try:
        with TestClient(app) as http:
            def stopped() -> list:
                row = next(p for p in http.get("/v1/overview").json()["projects"] if p["id"] == "demo")
                return [row["stopped"], http.get("/v1/projects/demo").json()["stopped"]]

            assert stopped() == [None, None]
            http.post("/v1/stop-all")
            assert all(stopped())
            assert http.post("/v1/projects/demo/lead").status_code == 201
            assert stopped() == [None, None]
    finally:
        e.close()


def test_a_kill_during_a_lead_hand_off_starts_no_fresh_lead(env):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await tools_of(client).handoff("note")
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check, env.mgr.adapter.check = True, check
        await env.mgr.request_handoff("demo", LEAD_RUN)
        await entered.wait()  # the old lead ended and the fresh one waits for its login check
        await env.mgr.kill_all()
        release.set()
        await env.until(lambda: env.agent("A-01")["status"] == "stopped")

    asyncio.run(go())
    assert lead_runs_in_db(env) == [LEAD_RUN]


def test_the_stalled_pass_restarts_nothing_in_a_killed_project(env):  # noqa: F811
    hang(env)
    env.task("left without a run", "building")

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        await env.mgr.kill_all()
        await flow.stalled_pass()
        await env.settle()

    asyncio.run(go())
    assert env.q("SELECT * FROM run") == [] and env.q("SELECT * FROM start_queue") == []


def test_stopping_a_lead_run_with_no_process_holds_too(env):  # noqa: F811
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                     " VALUES ('demo', ?, 'u1', 'A-01', 'build', 'running', '2026-01-01T00:00:00+00:00',"
                     " '2026-01-01T00:00:00+00:00')", (LEAD_RUN,))
    env.conn.commit()
    asyncio.run(env.mgr.stop("demo", LEAD_RUN))
    assert env.mgr.stopped_line("demo")


def test_a_person_can_resume_the_stopped_lead(env):  # noqa: F811
    hang(env)

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        await env.mgr.stop("demo", LEAD_RUN)
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "interrupted")
        await env.mgr.resume_run("demo", LEAD_RUN, manual=True)
        await env.settle()
        assert env.mgr.stopped_line("demo") is None
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(lead_runs_in_db(env)) == 2


def test_an_approval_saved_during_a_stop_says_so(tmp_path, repo):
    app = create_app(tmp_path / "db" / "app.db")
    conn = db.connect(app.state.db_path)
    try:
        write_template(repo, "Demo", "demo")
        sync_project(conn, repo)

        def raised(title) -> str:
            return approvals.raise_gate(conn, app.state.bus, "demo", "risky", title, agent_id="A-05",
                                        role="backend-dev", action="Bash(npm publish)").approval["id"]

        with TestClient(app) as http:
            def approve(aid) -> dict:
                return http.post(f"/v1/projects/demo/approvals/{aid}/decide", json={"outcome": "approve"}).json()

            assert "stopped" not in approve(raised("one"))
            http.post("/v1/stop-all")
            assert "Nothing starts until you start the lead" in approve(raised("two"))["stopped"]
    finally:
        conn.close()


def test_a_stopped_project_queues_no_lead_start_either(env):  # noqa: F811
    env.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")  # no free slot: it would wait
    env.conn.commit()

    async def go():
        await env.mgr.kill_all()
        try:
            await wire(env).ensure("demo")
        except RunError as e:
            return e.code

    assert asyncio.run(go()) == "START_STOPPED"
    assert env.mgr.queued("demo") == []


@pytest.mark.parametrize("how", ["kill_all", "stop"])
def test_a_stop_that_cannot_be_saved_still_stops_the_run(env, how):  # noqa: F811
    hang(env)
    env.conn.execute("CREATE TRIGGER broken BEFORE INSERT ON start_stop BEGIN SELECT RAISE(ABORT, 'broken'); END")
    env.conn.commit()

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        with pytest.raises(sqlite3.Error):  # the caller hears that the stop was not saved
            await (env.mgr.kill_all() if how == "kill_all" else env.mgr.stop("demo", LEAD_RUN))
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "interrupted")

    asyncio.run(go())


def test_an_unasked_lead_start_swallows_a_stop_and_no_other_refusal(env):  # noqa: F811
    hang(env)

    async def go():
        lead = wire(env)
        await env.mgr.kill_all()
        await lead.on_lead_approval("demo", "AP-1")  # stopped: nothing happens, nobody gets an error
        assert lead_runs_in_db(env) == []
        env.conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND id = 'A-01'")
        env.conn.commit()
        with pytest.raises(RunError) as e:
            await lead.on_lead_approval("demo", "AP-2")
        return e.value.code

    assert asyncio.run(go()) == "NO_LEAD_AGENT"


@pytest.mark.parametrize("lead_is", ["live", "queued", "waiting to restart", "still starting"])
def test_kill_gives_the_leads_question_to_the_human_once_and_starts_nothing(env, lead_is):  # noqa: F811
    autonomous(env.conn)
    asked = ask(env.conn, env.bus)
    if lead_is == "waiting to restart":
        crash_then_hang(env)
    else:
        hang(env)
    if lead_is == "queued":
        env.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")  # no free slot
        env.conn.commit()

    async def go():
        lead = wire(env, backoff=0.3)
        env.mgr.lead_gone_hook = lead.escalate_run_ended
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        if lead_is == "still starting":
            env.mgr.auth_check, env.mgr.adapter.check = True, check
        start = asyncio.create_task(lead.ensure("demo"))
        if lead_is == "still starting":
            await entered.wait()
        else:
            await start
        if lead_is == "waiting to restart":
            await env.until(lambda: env.run(LEAD_RUN)["status"] == "failed")
        await env.mgr.kill_all()
        release.set()
        if lead_is == "still starting":
            with pytest.raises(RunError):
                await start
        if lead_is == "waiting to restart":
            await env.until(lambda: audited(env, "did not restart lead"))
        await env.until(lambda: state(env.conn, asked) == WITH_HUMAN)
        await env.settle()

    asyncio.run(go())
    assert len(env.q("SELECT 1 FROM audit_event WHERE object_id = ? AND action LIKE '%escalat%'", asked)) == 1
    assert lead_runs_in_db(env) == ([LEAD_RUN] if lead_is in ("live", "waiting to restart") else [])
    assert env.mgr.queued("demo") == []


# only a person's start from the screens lifts a stop -------------------------------------

MCP_REFUSAL = "Only the user can start it again, in the moshpit UI."
WORKER_RUN = "A-05.1"


def stop_rows(env) -> list:
    return env.q("SELECT scope FROM start_stop")


async def lead_and_worker(env):
    """A live lead and a live builder, both with a session to resume."""
    hang(env)
    tid = env.task("one", "ready")
    await wire(env).ensure("demo")
    await env.mgr.start_run("demo", "A-05", tid)
    await env.settle()


@pytest.mark.parametrize("how, run_id, words", [
    ("kill", LEAD_RUN, MCP_REFUSAL), ("stop", LEAD_RUN, MCP_REFUSAL),
    ("kill", WORKER_RUN, "The user must start the lead in the moshpit UI first.")])
def test_a_resume_nobody_at_the_screen_asked_for_is_refused_and_the_stop_stays(env, how, run_id, words):  # noqa: F811
    async def go():
        await lead_and_worker(env)
        await (env.mgr.kill_all() if how == "kill" else env.mgr.stop("demo", run_id))
        await env.until(lambda: env.run(run_id)["status"] == "interrupted")
        before = stop_rows(env)
        with pytest.raises(RunError) as e:
            await env.mgr.resume_run("demo", run_id)
        assert e.value.code == "START_STOPPED" and words in e.value.message
        assert stop_rows(env) == before and before
        await env.mgr.stop_all()

    asyncio.run(go())


def test_without_a_stop_a_resume_works_as_before(env):  # noqa: F811
    async def go():
        await lead_and_worker(env)
        await env.mgr.stop_all()  # the server going down, not a person's stop
        await env.until(lambda: not env.mgr.live)
        await env.mgr.resume_run("demo", WORKER_RUN)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(env.q("SELECT 1 FROM run WHERE agent_id = 'A-05'")) == 2



@pytest.mark.parametrize("how", ["resume", "start"])
def test_a_start_that_fails_to_launch_keeps_the_stop(env, how):  # noqa: F811
    async def go():
        await lead_and_worker(env)
        await env.mgr.stop("demo", LEAD_RUN)
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "interrupted")

        async def broken(*args):
            raise RuntimeError("no CLI")

        env.mgr.adapter.start = env.mgr.adapter.resume = broken
        if how == "resume":
            await env.mgr.resume_run("demo", LEAD_RUN, manual=True)
        else:
            await env.mgr.start_lead("demo", manual=True)
        await env.settle()
        assert env.mgr.stopped_line("demo")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_the_control_mcp_cannot_lift_a_kill(mc):  # noqa: F811
    f, m = mc
    conn = db.connect(f.c.app.state.db_path)
    try:
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, session_id, started_at, created_at)"
                     " VALUES ('demo', ?, 'u1', 'A-01', 'build', 'interrupted', 'S1', '2026-01-01T00:00:00+00:00',"
                     " '2026-01-01T00:00:00+00:00')", (LEAD_RUN,))
        conn.commit()
        f.c.post("/v1/stop-all")
        err, text = m.call("resume_run", project_id="demo", run_id=LEAD_RUN)
        assert err and "START_STOPPED" in text and MCP_REFUSAL in text
        assert conn.execute("SELECT 1 FROM start_stop").fetchone()
    finally:
        conn.close()


def test_the_screens_resume_lifts_the_stop(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    hang(e)
    e.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, session_id, started_at, created_at)"
                   " VALUES ('demo', ?, 'u9', 'A-01', 'build', 'interrupted', 'S1', '2026-01-01T00:00:00+00:00',"
                   " '2026-01-01T00:00:00+00:00')", ('A-01.9',))
    e.conn.execute("UPDATE agent SET task_id = NULL WHERE project_id = 'demo' AND id = 'A-01'")
    e.conn.commit()
    app = create_app(e.db_path)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, False
    try:
        with TestClient(app) as http:
            http.post("/v1/stop-all")
            r = http.post("/v1/projects/demo/runs/A-01.9/resume")
            assert r.status_code == 201, r.text
            assert http.get("/v1/projects/demo").json()["stopped"] is None
    finally:
        e.close()


# a start decided before a Kill the amps never happens ------------------------------------

def _builders(env, n: int, status: str) -> list:
    ids = [env.task(f"t{i}", status) for i in range(n)]
    for tid, agent in zip(ids, ("A-05", "A-06"), strict=True):
        env.conn.execute("UPDATE task SET agent_id = ? WHERE project_id = 'demo' AND id = ?", (agent, tid))
    env.conn.commit()
    return ids


def test_a_kill_during_a_dispatch_pass_stops_the_rest_of_the_pass(env):  # noqa: F811
    hang(env)
    ids = _builders(env, 2, "ready")
    env.conn.execute("UPDATE task SET role_id = 'frontend-dev' WHERE project_id = 'demo' AND id = ?", (ids[1],))
    env.conn.execute("UPDATE task SET agent_id = NULL WHERE project_id = 'demo'")
    env.conn.commit()

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        entered, release, checks = asyncio.Event(), asyncio.Event(), []

        async def check(seat):
            checks.append(seat)
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check, env.mgr.adapter.check = True, check
        with flow.conn() as c:  # the pass has two tasks to start
            assert len([r for r in flow.dispatcher.evaluate(c, "demo") if r["agent_id"]]) == 2
        job = asyncio.create_task(flow.dispatcher.run_pass("demo"))
        await entered.wait()
        await env.mgr.kill_all()
        release.set()
        await job
        await env.settle()

    asyncio.run(go())
    assert env.q("SELECT id FROM run") == []


@pytest.mark.parametrize("path", ["parked", "sent back", "dispatched", "background step"])
def test_a_start_decided_before_a_kill_never_happens(env, path):  # noqa: F811
    hang(env)
    ids = _builders(env, 2, {"parked": "building", "sent back": "review"}.get(path, "ready"))
    if path == "parked":
        for tid, agent in zip(ids, ("A-05", "A-06"), strict=True):
            env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, payload, queued_at) VALUES"
                             " ('demo', ?, 'builder_restart', 'backend-dev', ?, '2026-01-01T00:00:00+00:00')",
                             (tid, db.dumps({"agent_id": agent})))
        env.conn.commit()

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check, env.mgr.adapter.check = True, check

        async def step():  # a step the flow runs on its own: it waits, then starts
            entered.set()
            await release.wait()
            await env.mgr.start_run("demo", "A-05", ids[0])

        if path == "parked":
            job = asyncio.create_task(flow.drain_start_queue())
        elif path == "sent back":
            job = asyncio.create_task(flow._send_back("demo", ids[0], "fix it"))
        elif path == "dispatched":
            job = asyncio.create_task(flow.dispatcher.run_pass("demo"))
        else:
            flow._spawn(step())
            job = asyncio.create_task(asyncio.sleep(0))
        await entered.wait()
        await env.mgr.kill_all()
        release.set()
        await job
        await env.settle()
        await flow.drain_start_queue()  # what the next run end does
        await env.settle()

    asyncio.run(go())
    assert env.q("SELECT id FROM run") == [] and env.q("SELECT * FROM start_queue") == []
    statuses = sorted(r["status"] for r in env.q("SELECT status FROM task"))
    if path == "parked":  # work under way is set aside; a task nobody had started on stays as it was
        assert statuses == ["stuck", "stuck"]
    elif path == "dispatched":
        assert statuses == ["ready", "stuck"]
    elif path == "sent back":
        assert env.q("SELECT status FROM task WHERE id = ?", ids[0])[0]["status"] == "stuck"


def test_a_queued_start_cut_off_by_a_kill_is_not_a_failure(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")
    env.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()
        await env.mgr.start_run("demo", "A-05", tid)

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check, env.mgr.adapter.check = True, check
        env.conn.execute("UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
        env.conn.commit()
        drain = asyncio.create_task(env.mgr._drain())
        await entered.wait()
        await env.mgr.kill_all()
        release.set()
        await drain

    asyncio.run(go())
    assert env.q("SELECT * FROM run") == [] and env.agent("A-05")["status"] == "paused"
    row = env.q("SELECT * FROM task WHERE id = ?", tid)[0]  # set aside by the Kill, not a failed start
    with env.mgr._db() as c:
        assert row["status"] == "stuck" and retry.stuck_via(c, "demo", tid) == stops.VIA


# work that reaches a stopped lead goes to the person -------------------------------------

@pytest.mark.parametrize("how", ["kill", "stop"])
def test_a_question_raised_after_a_stop_goes_to_the_human_at_once(env, how):  # noqa: F811
    autonomous(env.conn)
    hang(env)

    async def go():
        lead = wire(env)
        if how == "kill":
            await env.mgr.kill_all()
        else:
            await lead.ensure("demo")
            await env.settle()
            await env.mgr.stop("demo", LEAD_RUN)
            await env.until(lambda: env.run(LEAD_RUN)["status"] == "interrupted")
        asked = ask(env.conn, env.bus)
        await lead.on_lead_approval("demo", asked)
        assert state(env.conn, asked) == WITH_HUMAN

    asyncio.run(go())


def test_a_start_while_the_lead_is_still_stopping_waits_and_starts_a_new_one(env):  # noqa: F811
    hang(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        real, release = env.mgr.adapter.stop, asyncio.Event()

        async def slow(handle, reason):
            await release.wait()  # a stop waits for the turn to end
            await real(handle, reason)

        env.mgr.adapter.stop = slow
        stopping = asyncio.create_task(env.mgr.stop("demo", LEAD_RUN))
        await asyncio.sleep(0)
        starting = asyncio.create_task(lead.ensure("demo", manual=True))
        await asyncio.sleep(0)
        release.set()
        await stopping
        run_id, started = await starting
        assert started and run_id != LEAD_RUN
        await env.settle()
        assert env.mgr.stopped_line("demo") is None
        env.mgr.adapter.stop = real
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_lead_start_is_refused_when_the_stop_cannot_be_read(env):  # noqa: F811
    env.conn.execute("DROP TABLE start_stop")
    env.conn.commit()
    with pytest.raises(sqlite3.Error):
        asyncio.run(wire(env).ensure("demo", manual=False))
    assert lead_runs_in_db(env) == []


def test_an_approval_is_saved_even_when_the_stop_cannot_be_read(tmp_path, repo):
    app = create_app(tmp_path / "db" / "app.db")
    conn = db.connect(app.state.db_path)
    try:
        write_template(repo, "Demo", "demo")
        sync_project(conn, repo)
        aid = approvals.raise_gate(conn, app.state.bus, "demo", "risky", "x", agent_id="A-05", role="backend-dev",
                                   action="Bash(npm publish)").approval["id"]
        conn.execute("DROP TABLE start_stop")
        conn.commit()
        with TestClient(app) as http:
            r = http.post(f"/v1/projects/demo/approvals/{aid}/decide", json={"outcome": "approve"})
            assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    finally:
        conn.close()


def test_a_stopped_worker_is_the_persons_to_start_again_and_their_start_lifts_it(env):  # noqa: F811
    async def go():
        await lead_and_worker(env)
        await env.mgr.stop("demo", WORKER_RUN)
        await env.until(lambda: env.run(WORKER_RUN)["status"] == "interrupted")
        with pytest.raises(RunError) as e:
            await env.mgr.resume_run("demo", WORKER_RUN)
        assert e.value.code == "START_STOPPED" and MCP_REFUSAL in e.value.message
        await env.mgr.resume_run("demo", WORKER_RUN, manual=True)
        await env.settle()
        assert stop_rows(env) == [] and env.q("SELECT * FROM stop_work") == []
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_persons_start_with_the_lead_already_up_lifts_a_leftover_stop(env):  # noqa: F811
    from moshpit import stops  # here: the file must import on the base, so its tests fail there for real

    hang(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        with db.connect(env.db_path) as c:
            stops.stop(c, "demo", stops.LEAD)
        assert await lead.ensure("demo", manual=True) == (LEAD_RUN, False)
        assert env.mgr.stopped_line("demo") is None
        await env.mgr.stop_all()

    asyncio.run(go())


# what the button is told --------------------------------------------------------------

@pytest.mark.parametrize("case, state, reason", [
    ("free", "running", None), ("no slot", "queued", None), ("no login", "failed", "not logged in")])
def test_the_lead_route_says_what_became_of_the_start(tmp_path, repo, monkeypatch, case, state, reason):
    e = Env(tmp_path, repo, monkeypatch)
    hang(e)
    if case == "no slot":
        e.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
        e.conn.commit()
    app = create_app(e.db_path)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, case == "no login"

    async def check(seat):
        return AuthStatus(False, None, "not logged in")

    e.mgr.adapter.check = check
    try:
        with TestClient(app) as http:
            body = http.post("/v1/projects/demo/lead").json()
            assert body["state"] == state, body
            assert (reason in body["reason"]) if reason else body["reason"] is None, body
    finally:
        e.close()


# a Kill while a build's checks run ------------------------------------------------------

@pytest.mark.parametrize("then", ["still stopped", "lead started again"])
def test_a_kill_during_the_checks_leaves_the_task_in_review(env, then):  # noqa: F811
    hang(env)
    tid = env.task("built", "ready")
    env.conn.execute("UPDATE project SET test_command = 'sleep 3' WHERE id = 'demo'")  # the Kill lands meanwhile
    env.conn.commit()

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        first = await env.mgr.start_run("demo", "A-05", tid)  # makes the worktree
        await env.settle()
        worktree = Path(env.q("SELECT worktree_path FROM task WHERE id = ?", tid)[0]["worktree_path"])
        (worktree / "work.txt").write_text("done\n")
        for args in (("add", "."), ("commit", "-qm", "work")):
            subprocess.run(["git", *args], cwd=worktree, check=True)
        await env.mgr.stop("demo", first["id"])
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        await flow.review_step_failed("demo", tid, "BROKEN", "the reviewer could not start")
        await flow.retry_review("demo", tid)
        await env.until(lambda: flow.checking, 30)
        await env.mgr.kill_all()
        if then == "lead started again":
            await wire(env).ensure("demo", manual=True)
        await env.until(lambda: not flow.background, 60)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.q("SELECT status FROM task WHERE id = ?", tid)[0]["status"] == "review"
    assert env.q("SELECT 1 FROM audit_event WHERE action = 'review not started'")
    assert [r["agent_id"] for r in env.q("SELECT agent_id FROM run WHERE agent_id != 'A-01'")] == ["A-05"]


def test_a_persons_start_of_a_worker_leaves_the_kill_in_place(env):  # noqa: F811
    async def go():
        await lead_and_worker(env)
        await env.mgr.kill_all()
        await env.until(lambda: env.run(WORKER_RUN)["status"] == "interrupted")
        await env.mgr.resume_run("demo", WORKER_RUN, manual=True)
        await env.settle()
        assert env.mgr.stopped_line("demo")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_start_while_the_kill_is_still_stopping_workers_gets_a_new_lead(env):  # noqa: F811
    env.sdk.behavior = hang_behavior()  # turns end on the interrupt: no stop waits out its grace and races the start
    tid = env.task("one", "ready")

    async def go():
        lead = wire(env)
        await env.mgr.start_run("demo", "A-05", tid)  # live before the lead: the Kill ends it first
        await lead.ensure("demo")
        await env.settle()
        entered, release = asyncio.Event(), asyncio.Event()
        stop = env.mgr.adapter.stop

        async def held(*args):
            entered.set()
            await release.wait()
            await stop(*args)

        env.mgr.adapter.stop = held
        kill = asyncio.create_task(env.mgr.kill_all())
        await entered.wait()  # the Kill waits on the worker; the lead's turn has not come
        start = asyncio.create_task(lead.ensure("demo", manual=True))
        await env.settle()
        release.set()
        await kill
        run_id, started = await start
        await env.settle()
        assert started and run_id != LEAD_RUN
        assert env.run(run_id)["status"] == "running" and env.run(LEAD_RUN)["status"] == "interrupted"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_kill_ends_the_runs_side_by_side(env):  # noqa: F811
    env.sdk.behavior = hang_behavior()
    tids = [env.task("one", "ready"), env.task("two", "ready")]

    async def go():
        for agent, tid in zip(("A-05", "A-06"), tids, strict=True):
            await env.mgr.start_run("demo", agent, tid)
        await env.settle()
        entered, release = [], asyncio.Event()
        stop = env.mgr.adapter.stop

        async def held(*args):
            entered.append(args)
            await release.wait()
            await stop(*args)

        env.mgr.adapter.stop = held
        kill = asyncio.create_task(env.mgr.kill_all())
        try:  # one slow worker must not hold up the next: a person's start waits for the lead's end only so long
            await env.until(lambda: len(entered) == 2, 5, "both stops asked")
        finally:
            release.set()
            await kill

    asyncio.run(go())


def retire_lead_agent(env):
    env.conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND id = 'A-01'")
    env.conn.commit()


def test_a_verdict_ask_swallows_a_stop_and_no_other_refusal(env):  # noqa: F811
    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        retire_lead_agent(env)
        with pytest.raises(GateError) as e:
            await flow._start_verdict("demo")
        return e.value.code

    assert asyncio.run(go()) == "NO_LEAD_AGENT"


def test_a_kill_during_a_drain_drops_the_next_queued_start_uncounted(env):  # noqa: F811
    hang(env)
    first, second = env.task("one", "building"), env.task("two", "building")

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        for tid, agent in ((first, "A-05"), (second, "A-06")):
            start_queue.enqueue(env.conn, "demo", tid, "builder_restart", "backend", {"agent_id": agent})
        env.conn.commit()
        launching, release, start = asyncio.Event(), asyncio.Event(), env.mgr.adapter.start

        async def held(*args, **kwargs):
            launching.set()
            await release.wait()
            return await start(*args, **kwargs)

        env.mgr.adapter.start = held
        drain = asyncio.create_task(flow.drain_start_queue())
        await asyncio.wait_for(launching.wait(), 10)
        kill = asyncio.create_task(env.mgr.kill_all())
        await env.until(lambda: env.mgr.kills == 1, 5, "the Kill is pressed")
        release.set()
        await asyncio.wait_for(asyncio.gather(drain, kill), 30)

    asyncio.run(go())
    assert env.q("SELECT * FROM start_queue WHERE task_id = ?", second) == []
    assert env.q("SELECT id FROM run WHERE agent_id = 'A-06'") == []
    # Kill empties the queue itself; the drain, which had read the row, drops it too instead of counting a failure
    logged = env.q("SELECT detail FROM audit_event WHERE object_id = ? AND action = 'dropped queued start'", second)
    assert any('"why": "stopped by you"' in r["detail"] for r in logged)


def test_a_persons_lead_start_gives_up_on_a_lead_that_does_not_end(env):  # noqa: F811
    hang(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo", manual=True)
        await env.settle()
        release, stop = asyncio.Event(), env.mgr.adapter.stop

        async def held(*args):
            await release.wait()
            await stop(*args)

        env.mgr.adapter.stop = held
        kill = asyncio.create_task(env.mgr.kill_all())
        try:
            await env.until(lambda: env.mgr.lead_stopping("demo"), 5, "the lead is being stopped")
            with pytest.raises(RunError) as e:  # bounded here, so a wait without end fails instead of hanging
                await asyncio.wait_for(lead.ensure("demo", manual=True), STOPPING_WAIT_S * 2)
            return e.value.code
        finally:
            release.set()
            await kill

    assert asyncio.run(go()) == "LEAD_STOPPING"
