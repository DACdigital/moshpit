"""One rule for every automatic start: a Kill the amps and a paused dispatcher hold it, a person's own start passes,
and the tasks a person stopped are set aside for the lead. Real run manager and flow service, fake SDK."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit import audit, db, stops
from moshpit.api import create_app
from moshpit.digest import build_digest
from moshpit.flow import start_queue
from moshpit.flow import retry
from moshpit.flow.service import FlowService
from moshpit.gates.errors import GateError
from moshpit.runs.manager import HANDOFF_PROMPT, RunError
from moshpit.workers.base import AuthStatus
from moshpit.workers.mcp import build_tools, tool_names
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_control_mcp import mc  # noqa: F401  (mc is a fixture)
from tests.test_lead import env, tools_of  # noqa: F401  (env is a fixture)
from tests.test_stop_means_stop import LEAD_RUN, audited, crash_then_hang, hang, lead_runs_in_db, wire


def flow_of(env) -> FlowService:
    return FlowService(env.db_path, env.bus, lambda: env.mgr, "human")


def task(env, tid) -> dict:
    return env.q("SELECT * FROM task WHERE id = ?", tid)[0]


def pause(env):
    flow_of(env).dispatcher.pause("demo", "human", "hold on")


def runs(env) -> list:
    return [r["id"] for r in env.q("SELECT id FROM run ORDER BY rowid")]


def test_a_paused_dispatcher_does_not_restart_a_stopped_lead(env):  # noqa: F811
    crash_then_hang(env)

    async def go():
        lead = wire(env, backoff=0.3)
        await lead.ensure("demo")
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "failed")
        pause(env)
        await env.until(lambda: audited(env, "did not restart lead"))

    asyncio.run(go())
    assert lead_runs_in_db(env) == [LEAD_RUN]


def test_kill_sets_the_tasks_aside_and_a_lead_start_brings_none_back(env):  # noqa: F811
    hang(env)
    t1, t2 = env.task("live one", "ready"), env.task("queued one", "ready")
    env.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        flow = flow_of(env)
        await env.mgr.start_run("demo", "A-05", t1)
        await env.mgr.start_run("demo", "A-06", t2)  # over the limit: queued
        await env.mgr.kill_all()
        await env.settle()
        env.conn.execute("UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
        env.conn.commit()
        before = runs(env)
        await wire(env).ensure("demo", manual=True)
        await env.settle()
        await flow.drain_start_queue()
        await flow.stalled_pass()
        await flow.dispatcher.run_pass("demo")
        await env.settle()
        assert runs(env) == before + [LEAD_RUN]
        await env.mgr.stop_all()

    asyncio.run(go())
    for tid in (t1, t2):
        row = task(env, tid)
        assert (row["status"], row["status_before_stuck"]) == ("stuck", "building")
        assert row["branch"] and row["worktree_path"]
    digest = build_digest(env.conn, "demo")
    set_aside = digest.split("## Stopped by the human")[1].split("\n## ")[0]
    assert t1 in set_aside and t2 in set_aside and "Stopped by you at " in set_aside


def test_a_parked_start_and_a_review_are_set_aside_too(env):  # noqa: F811
    parked, reviewed = env.task("parked", "building"), env.task("in review", "review")
    env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, queued_at) VALUES"
                     " ('demo', ?, 'builder_restart', 'backend-dev', '2026-01-01T00:00:00+00:00'),"
                     " ('demo', ?, 'review', 'reviewer', '2026-01-01T00:00:00+00:00')", (parked, reviewed))
    env.conn.commit()
    asyncio.run(env.mgr.kill_all())
    assert [task(env, t)["status"] for t in (parked, reviewed)] == ["stuck", "stuck"]
    assert task(env, reviewed)["status_before_stuck"] == "review"


def test_a_task_nobody_was_starting_is_left_alone(env):  # noqa: F811
    idle = env.task("merge wait", "review")
    asyncio.run(env.mgr.kill_all())
    assert task(env, idle)["status"] == "review"


def test_a_killed_project_refuses_an_automatic_start_before_touching_the_task(env):  # noqa: F811
    tid = env.task("one", "ready")

    async def go():
        await env.mgr.kill_all()
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", tid)
        return e.value.code

    assert asyncio.run(go()) == "START_STOPPED"
    assert task(env, tid)["status"] == "ready" and task(env, tid)["worktree_path"] is None
    assert runs(env) == []


def test_a_persons_start_after_a_kill_lifts_it_for_that_work_only(env):  # noqa: F811
    hang(env)
    mine, other = env.task("mine", "ready"), env.task("other", "ready")

    async def go():
        await env.mgr.kill_all()
        with stops.by_person():
            first = await env.mgr.start_run("demo", "A-05", mine)
        await env.settle()
        await env.mgr.stop_all()  # the server going down, not a person's stop
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        await env.mgr.start_run("demo", "A-05", mine)  # a follow-up of the same work, asked by moshpit
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-06", other)
        assert e.value.code == "START_STOPPED"
        with env.mgr._db() as c:
            assert stops.killed(c, "demo")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_persons_action_stops_counting_when_it_is_over(env):  # noqa: F811
    async def go():
        later = asyncio.Event()

        async def after():
            await later.wait()
            return stops.asked()

        with stops.by_person():
            assert stops.asked()
            spawned = asyncio.create_task(after())  # inherits the context, as a run's own tasks do
        later.set()
        return await spawned

    assert asyncio.run(go()) is False


def test_a_paused_dispatcher_refuses_automatic_starts_and_passes_a_persons(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        pause(env)
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", tid)
        assert e.value.code == "START_HELD"
        with stops.by_person():
            await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(runs(env)) == 1


def test_a_start_refused_by_the_pause_stays_parked_and_runs_after_resume(env):  # noqa: F811
    hang(env)
    tid = env.task("sent back", "building")

    async def go():
        flow = flow_of(env)
        pause(env)
        flow.queue_start("demo", tid, "builder_restart", "backend-dev", {"agent_id": "A-05", "prompt": "fix"})
        for _ in range(start_queue.MAX_FAILURES + 1):  # waiting is not failing
            await flow.drain_start_queue()
        assert runs(env) == [] and task(env, tid)["status"] == "building"
        flow.dispatcher.resume("demo", "human", "go on")
        await env.until(lambda: runs(env))
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_run_queued_before_the_pause_waits_in_the_queue(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")
    env.conn.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        flow = flow_of(env)
        await env.mgr.start_run("demo", "A-05", tid)
        pause(env)
        env.conn.execute("UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
        env.conn.commit()
        await env.mgr.wake_queue()
        assert runs(env) == [] and env.mgr.queued("demo")
        flow.dispatcher.resume("demo", "human", "go on")
        await env.until(lambda: runs(env))
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_live_run_still_hands_off_under_a_pause(env):  # noqa: F811
    tid = env.task("one", "ready")

    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await tools_of(client).handoff("note")
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        with stops.by_person():
            first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        pause(env)
        await env.mgr.request_handoff("demo", first["id"])
        await env.until(lambda: len(runs(env)) == 2)
        await env.mgr.stop_all()

    asyncio.run(go())


def test_stopping_one_builder_holds_its_task_until_a_person_starts_it(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.stop("demo", run["id"])
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        await flow.stalled_pass()
        await env.settle()
        assert task(env, tid)["status"] == "building" and runs(env) == [run["id"]]
        assert env.q("SELECT * FROM start_queue") == []
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", tid)
        assert e.value.code == "START_STOPPED" and tid in e.value.message
        await env.mgr.resume_run("demo", run["id"], manual=True)
        await env.settle()
        with env.mgr._db() as c:
            assert stops.work_stopped_at(c, "demo", tid) is None
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(runs(env)) == 2


def test_a_person_can_resume_the_run_of_a_task_a_kill_set_aside(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.kill_all()
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        assert task(env, tid)["status"] == "stuck"
        await wire(env).ensure("demo", manual=True)  # the Kill is lifted; the task stays set aside
        with pytest.raises(RunError) as e:
            await env.mgr.resume_run("demo", run["id"])  # nobody at the screen asked
        assert e.value.code == "START_STOPPED" and task(env, tid)["status"] == "stuck"
        await env.mgr.resume_run("demo", run["id"], manual=True)
        assert task(env, tid)["status"] == "building"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_review_stopped_by_a_kill_can_be_retried(env):  # noqa: F811
    tid = env.task("in review", "review")
    env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, queued_at)"
                     " VALUES ('demo', ?, 'review', 'reviewer', '2026-01-01T00:00:00+00:00')", (tid,))
    env.conn.execute("UPDATE project SET test_command = 'true' WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        await env.mgr.kill_all()
        with stops.by_person():
            return await flow_of(env).retry_review("demo", tid)

    assert asyncio.run(go())["status"] == "review"


def test_the_api_counts_a_start_from_a_screen_as_a_persons(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    hang(e)
    tid, other = e.task("one", "ready"), e.task("two", "ready")
    app = create_app(e.db_path)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, False  # no real Claude behind the app
    try:
        with TestClient(app) as http:
            http.post("/v1/stop-all")
            row = http.get("/v1/projects/demo").json()
            assert row["stopped"].endswith("Nothing starts until you start the lead.")
            r = http.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": tid})
            assert r.status_code == 201, r.text
            r = http.post(f"/v1/projects/demo/tasks/{other}/assign", json={"agent_id": "A-06"})
            assert r.status_code < 300, r.text
    finally:
        e.close()


def test_a_stopped_lead_run_holds_only_the_lead_and_the_line_says_so(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        await env.mgr.stop("demo", LEAD_RUN)
        assert env.mgr.stopped_line("demo").endswith("Other agents can still start; check Runs.")
        await env.mgr.start_run("demo", "A-05", tid)  # moshpit's own start of a worker still goes
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(runs(env)) == 2


def test_a_kill_while_a_task_start_is_in_flight_leaves_the_task_set_aside(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(seat):
            entered.set()
            await release.wait()
            return AuthStatus(True, "ok")

        env.mgr.auth_check, env.mgr.adapter.check = True, check
        start = asyncio.create_task(env.mgr.start_run("demo", "A-05", tid))
        await entered.wait()
        await env.mgr.kill_all()
        release.set()
        with pytest.raises(RunError):
            await start

    asyncio.run(go())
    assert task(env, tid)["status"] == "stuck" and runs(env) == []


def test_the_lead_can_start_a_set_aside_task_and_no_other_stuck_one(env):  # noqa: F811
    hang(env)
    mine, gave_up = env.task("stopped", "ready"), env.task("builder gave up", "stuck")

    async def go():
        flow = flow_of(env)
        await env.mgr.start_run("demo", "A-05", mine)
        await env.settle()
        await env.mgr.kill_all()
        await env.settle()
        before = task(env, mine)
        await wire(env).ensure("demo", manual=True)
        with pytest.raises(GateError) as e:
            await flow.restart_stopped("demo", gave_up, actor_id="A-01")
        assert e.value.code == "NOT_SET_ASIDE"
        await flow.restart_stopped("demo", mine, actor_id="A-01")
        assert task(env, mine)["status"] == "ready" and task(env, mine)["branch"] == before["branch"]
        await flow.dispatcher.run_pass("demo")
        assert task(env, mine)["status"] == "building"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_only_the_lead_gets_the_tool_that_starts_a_set_aside_task():
    asked = []

    class Tools:
        async def task_restart(self, task_id):
            asked.append(task_id)
            return "ok"

    assert "moshpit_task_restart" in tool_names(True, "lead")
    assert "moshpit_task_restart" not in tool_names(False, "backend-dev")
    tool = {t.name: t for t in build_tools(Tools(), True, "lead")}["moshpit_task_restart"]
    asyncio.run(tool.handler({"task_id": "T-1"}))
    assert asked == ["T-1"]


def test_a_kill_leaves_a_task_nobody_was_working_on_as_it_is(env):  # noqa: F811
    tid = env.task("not started", "ready")
    env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, queued_at)"
                     " VALUES ('demo', ?, 'builder_restart', 'backend-dev', '2026-01-01T00:00:00+00:00')", (tid,))
    env.conn.commit()

    asyncio.run(env.mgr.kill_all())
    assert task(env, tid)["status"] == "ready" and env.q("SELECT * FROM start_queue") == []


def test_nothing_restarts_a_worker_without_a_task_that_a_person_stopped(env):  # noqa: F811
    hang(env)

    async def go():
        run = await env.mgr.start_phase_run("demo", "A-02", "read the notes")
        await env.settle()
        await env.mgr.stop("demo", run["id"])
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        with pytest.raises(RunError) as e:
            await env.mgr.start_phase_run("demo", "A-02", "again")
        assert e.value.code == "START_STOPPED"
        with stops.by_person():
            await env.mgr.start_phase_run("demo", "A-02", "again")
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert len(runs(env)) == 2


def test_the_review_a_person_retries_during_a_kill_really_starts(env):  # noqa: F811
    hang(env)
    tid = env.task("in review", "ready")
    env.conn.execute("UPDATE project SET test_command = 'true' WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        flow = flow_of(env)
        first = await env.mgr.start_run("demo", "A-05", tid)  # makes the worktree
        await env.settle()
        worktree = Path(task(env, tid)["worktree_path"])
        (worktree / "work.txt").write_text("done\n")
        for args in (("add", "."), ("commit", "-qm", "work")):
            subprocess.run(["git", *args], cwd=worktree, check=True)
        await env.mgr.stop("demo", first["id"], by_moshpit=True)
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        env.conn.execute("INSERT INTO start_queue (project_id, task_id, kind, role, queued_at)"
                         " VALUES ('demo', ?, 'review', 'reviewer', '2026-01-01T00:00:00+00:00')", (tid,))
        env.conn.commit()
        await env.mgr.kill_all()  # with the review parked: the task is set aside
        assert task(env, tid)["status"] == "stuck"
        with stops.by_person():
            await flow.retry_review("demo", tid)
        await env.until(lambda: len(runs(env)) == 2, 15)  # the reviewer, although the Kill still holds the project
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.q("SELECT agent_id FROM run ORDER BY rowid")[1]["agent_id"] != "A-05"


def test_the_lead_cannot_retry_the_review_of_work_a_person_stopped(env):  # noqa: F811
    hang(env)
    tid = env.task("stopped one", "ready")
    env.conn.execute("UPDATE project SET test_command = 'true' WHERE id = 'demo'")
    env.conn.commit()

    first_run = "A-05.1"

    async def go():
        flow = flow_of(env)
        first = await env.mgr.start_run("demo", "A-05", tid)
        assert first["id"] == first_run
        await env.settle()
        worktree = Path(task(env, tid)["worktree_path"])
        (worktree / "work.txt").write_text("done\n")
        for args in (("add", "."), ("commit", "-qm", "work")):
            subprocess.run(["git", *args], cwd=worktree, check=True)
        await env.mgr.stop("demo", first["id"])  # the person stops this work
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        await flow.review_step_failed("demo", tid, "BROKEN", "the reviewer could not start")
        with pytest.raises(GateError) as e:
            await flow.retry_review("demo", tid, by="lead", actor_id="A-01")
        assert e.value.code == "START_STOPPED" and tid in e.value.message
        assert task(env, tid)["status"] == "stuck"
        await env.settle()

    asyncio.run(go())
    assert [r for r in runs(env) if r != LEAD_RUN] == [first_run] and env.q("SELECT * FROM start_queue") == []


@pytest.mark.parametrize("kill", [True, False])
def test_a_discovery_message_from_the_control_mcp_starts_nothing_that_is_stopped(mc, kill):  # noqa: F811
    f, m = mc
    conn = db.connect(f.c.app.state.db_path)
    try:
        if kill:
            f.c.post("/v1/stop-all")
        else:  # the person stopped the analyst
            conn.execute("INSERT INTO stop_work (project_id, work, stopped_at) VALUES ('demo', 'A-02',"
                         " '2026-01-01T00:00:00+00:00')")
            conn.commit()
        m.call("discovery_post", project_id="demo", text="A tiny add function.", to="analyst")
        f.until(lambda: not f.c.app.state.flow.background, "the flow settled")
        assert [r[0] for r in conn.execute("SELECT agent_id FROM run")] == []
    finally:
        conn.close()


def test_work_left_with_nothing_on_it_is_picked_up_when_the_stop_is_lifted(env):  # noqa: F811
    hang(env)
    tid = env.task("built", "ready")

    async def go():
        flow = flow_of(env)
        first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        worktree = Path(task(env, tid)["worktree_path"])
        (worktree / "work.txt").write_text("done\n")
        for args in (("add", "."), ("commit", "-qm", "work")):
            subprocess.run(["git", *args], cwd=worktree, check=True)
        await env.mgr.stop("demo", first["id"], by_moshpit=True)
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        env.mgr.flow = flow  # from here on: the setup's own run end must not restart anything
        await env.mgr.kill_all()  # nothing works on the task, so the Kill sets nothing aside
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        await flow.stalled_pass()
        assert [r["agent_id"] for r in env.q("SELECT agent_id FROM run")] == ["A-05"]  # stopped: left alone
        await wire(env).ensure("demo", manual=True)
        await env.until(lambda: any(r["agent_id"] not in ("A-01", "A-05") for r in env.q("SELECT agent_id FROM run")),
                        30, "a reviewer")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_task_that_moved_on_is_no_stuck_review(env):  # noqa: F811
    tid = env.task("moved on", "ready")
    audit.record(env.conn, "demo", "changed task status", "task", tid, {"to": "stuck", "via": retry.VIA},
                 actor_type="moshpit", actor_id="moshpit")
    env.conn.commit()
    assert retry.review_step_stuck(env.conn, "demo", tid) is False  # its history says stuck; the task no longer is


def test_a_resume_pressed_just_before_a_kill_leaves_the_task_set_aside(env):  # noqa: F811
    hang(env)
    tid = env.task("stopped", "ready")

    async def go():
        first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.kill_all()
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        with stops.decision(env.mgr.kills - 1), pytest.raises(RunError) as e:  # decided before that Kill
            await env.mgr.resume_run("demo", first["id"], manual=True)
        assert e.value.code == "START_STOPPED" and task(env, tid)["status"] == "stuck"

    asyncio.run(go())
