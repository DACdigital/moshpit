"""Work refused while a stop or a pause holds is not lost: it is made when the hold lifts, or says why it waits."""

import asyncio
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from moshpit import stops
from moshpit.flow import acceptance, discovery
from moshpit.flow.service import FlowService
from moshpit.gates import tasks
from moshpit.gates.errors import GateError
from tests.test_flow import PLAN, build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_lead import env  # noqa: F401  (env is a fixture)
from tests.test_stop_all_starts import flow_of, pause, runs, set_command, task
from tests.test_stop_means_stop import LEAD_RUN, audited, crash_then_hang, hang, wire

pytestmark = pytest.mark.usefixtures("short_stop_grace")


@pytest.mark.parametrize("how", ["pause", "kill"])
def test_a_spec_rejected_during_a_hold_reaches_the_planner_after_it(build_flow, how):  # noqa: F811
    f, prompts = build_flow, []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.plan_write(PLAN)
            await tools.done("planned", [])

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    gate = f.until(lambda: [a["id"] for a in f.approvals("spec")], "the spec gate")[0]
    f.until(lambda: not f.sql("SELECT 1 FROM run WHERE status = 'running' AND agent_id = 'A-04'"), "the planner ended")
    if how == "pause":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "x"}))
    else:
        assert f.c.post("/v1/stop-all").status_code == 200
    f.ok(f.decide(gate, "reject", note="say what x is"))
    f.until(lambda: f.sql("SELECT 1 FROM held_step"), "the refused start is kept")
    assert len(prompts) == 1
    if how == "pause":
        f.ok(f.post("/build/dispatcher/resume", {"reason": "x"}))
    else:
        assert f.post("/lead").status_code in (200, 201)
    f.until(lambda: len(prompts) == 2 and "say what x is" in prompts[1], "the planner got the note")
    f.until(lambda: not f.sql("SELECT 1 FROM held_step"), "nothing is left held")


def test_passes_during_a_kill_do_not_use_up_the_scenario_writers_restarts(env):  # noqa: F811
    hang(env)
    Path(env.q("SELECT repo_path FROM project WHERE id = 'demo'")[0]["repo_path"], ".moshpit", "project.yaml"
         ).open("a").write("\nacceptance: true\nacceptance_command: x {item}\n")
    with env.mgr._db() as c:
        assert acceptance.settings(dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()))["on"]
        assert acceptance.claim(c, "demo", "R-1")
        c.commit()

    async def go():
        flow = flow_of(env)
        await env.mgr.kill_all()
        for _ in range(4):
            await flow.acceptance_step("demo")
        assert runs(env) == []
        await wire(env).ensure("demo", manual=True)
        await flow.acceptance_step("demo")
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE agent_id != 'A-01'"), 10, "a scenario writer")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_resume_run_on_a_stopped_reviewer_puts_the_task_back_in_review(env):  # noqa: F811
    hang(env)
    tid = env.task("in review", "ready")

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
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        env.mgr.flow = flow
        review = await flow.start_review("demo", tid)
        await env.settle()
        await env.mgr.stop("demo", review["id"])
        await env.until(lambda: task(env, tid)["status"] == "stuck")
        new = await env.mgr.resume_run("demo", review["id"], manual=True)
        await env.settle()
        assert task(env, tid)["status"] == "review"
        await flow.review_report("demo", review["agent_id"], new["id"], tid, "changes", "s",
                                 [{"severity": "blocking", "file": "work.txt", "line": 1, "text": "bad"}])
        await env.until(lambda: task(env, tid)["status"] == "building", 10, "back to the builder")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_ready_task_of_a_stopped_worker_says_why_and_blocks_no_other(env):  # noqa: F811
    hang(env)
    one, two = env.task("one", "ready"), env.task("two", "ready")
    env.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
    env.conn.commit()

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", one)
        await env.settle()
        await env.mgr.stop("demo", run["id"])
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        for to in ("stuck", "ready"):
            tasks.transition(env.conn, env.bus, "demo", one, to, actor_id="human")
        out = await flow.dispatcher.run_pass("demo")
        await env.settle()
        assert task(env, two)["status"] == "building", out
        with flow.conn() as c:
            waits = {r["task_id"]: r["reason"] for r in flow.dispatcher.evaluate(c, "demo")}
        assert waits[one].startswith("Stopped by you at ")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_the_restart_tool_refuses_a_set_aside_task_whose_worker_was_stopped(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.stop("demo", run["id"])
        await env.mgr.kill_all()
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        await wire(env).ensure("demo", manual=True)
        await env.settle()
        with pytest.raises(GateError) as e:
            await flow.restart_stopped("demo", tid, actor_id="A-01")
        assert e.value.code == "START_STOPPED" and task(env, tid)["status"] == "stuck"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_lead_that_crashes_during_a_pause_comes_back_after_it(env):  # noqa: F811
    crash_then_hang(env)

    async def go():
        lead = wire(env, backoff=0.3)
        flow = flow_of(env)
        env.mgr.flow = flow
        await lead.ensure("demo")
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "failed")
        pause(env)
        await env.until(lambda: audited(env, "did not restart lead"))
        assert runs(env) == [LEAD_RUN]
        flow.dispatcher.resume("demo", "human", "go on")
        await env.until(lambda: len(runs(env)) == 2, 10, "a new lead")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_verdict_asked_during_a_pause_waits_for_the_human(env):  # noqa: F811
    hang(env)

    async def go():
        flow = flow_of(env)
        pause(env)
        await flow._start_verdict("demo")

    asyncio.run(go())
    assert env.q("SELECT lead_silent FROM discovery WHERE project_id = 'demo'")[0]["lead_silent"] == 1


def test_a_new_kill_ends_what_a_person_had_lifted(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        await env.mgr.kill_all()
        with stops.by_person():
            first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.kill_all()
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")

    asyncio.run(go())
    assert env.q("SELECT * FROM stop_lift") == []


def test_the_stalled_pass_leaves_stopped_work_alone(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.stop("demo", run["id"])
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        for _ in range(2):
            await flow.stalled_pass()

    asyncio.run(go())
    assert task(env, tid)["status"] == "building"
    assert env.q("SELECT 1 FROM audit_event WHERE action = 'restarted stalled task'") == []


def test_a_scenario_note_sent_back_during_a_kill_reaches_the_writer_after_it(env):  # noqa: F811
    hang(env)
    with env.mgr._db() as c:
        assert acceptance.claim(c, "demo", "R-1")
        c.commit()

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        await env.mgr.kill_all()
        with flow.conn() as c:
            flow.scenarios_rejected(c, {"project_id": "demo", "payload": {"item_id": "R-1"},
                                        "decision_note": "cover a negative sum"})
        await env.until(lambda: env.q("SELECT 1 FROM held_step"), 10, "the note is kept")
        assert runs(env) == []
        await wire(env).ensure("demo", manual=True)
        flow.replay_held()
        await env.until(lambda: not env.q("SELECT 1 FROM held_step"), 10, "nothing is left held")
        assert env.q("SELECT 1 FROM run WHERE agent_id != 'A-01'")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_background_step_that_succeeds_is_not_kept_and_reports_no_failure(env, caplog):  # noqa: F811
    hang(env)
    with env.mgr._db() as c:
        assert acceptance.claim(c, "demo", "R-1")
        c.commit()

    async def go():
        flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
        with flow.conn() as c:
            flow.scenarios_rejected(c, {"project_id": "demo", "payload": {"item_id": "R-1"}, "decision_note": "again"})
        await env.until(lambda: env.q("SELECT 1 FROM run") and not flow.background, 10, "the step ended")
        await env.mgr.stop_all()

    asyncio.run(go())
    assert [r.message for r in caplog.records if r.message.startswith("background step")] == []
    assert env.q("SELECT * FROM held_step") == []


def prompts(env) -> list:
    return [p for client in env.sdk.clients for p in client.prompts]


async def in_review(env, tid):
    """A task whose builder has finished: nothing runs on it and it waits for its merge."""
    run = await env.mgr.start_run("demo", "A-05", tid)
    await env.settle()
    await env.mgr.stop("demo", run["id"], by_moshpit=True)
    await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
    env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
    env.conn.commit()


NOTE = "The merge was rejected. The note: rename the flag"


@pytest.mark.parametrize("meanwhile", ["nothing", "another task"])
def test_a_note_sent_back_during_a_kill_reaches_the_builder(env, meanwhile):  # noqa: F811
    hang(env)
    one, two = env.task("one", "ready"), env.task("two", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, one)
        env.mgr.flow = flow
        await env.mgr.kill_all()
        await flow._send_back("demo", one, NOTE)
        if meanwhile == "another task":  # its lift replays what is held, while the Kill still holds the first task
            with stops.by_person():
                other = await env.mgr.start_run("demo", "A-06", two)
            await env.until(lambda: audited(env, "dropped queued start") and not flow.background, 10, "the replay")
            await env.mgr.stop("demo", other["id"], by_moshpit=True)
            await env.until(lambda: env.run(other["id"])["status"] == "interrupted" and not flow.background)
        await wire(env).ensure("demo", manual=True)
        await env.until(lambda: any("rename the flag" in p for p in prompts(env)), 10, "the note")
        if meanwhile == "nothing":  # the kept start itself was made, not a stalled restart
            assert not audited(env, "restarted stalled task")
        assert all(p.count("rename the flag") <= 1 for p in prompts(env))
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_note_parked_by_a_pause_outlives_a_kill(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        env.mgr.flow = flow
        pause(env)
        await flow._send_back("demo", tid, NOTE)
        assert env.q("SELECT 1 FROM start_queue")
        await env.mgr.kill_all()
        flow.dispatcher.resume("demo", "human", "go on")
        await wire(env).ensure("demo", manual=True)
        await flow.restart_stopped("demo", tid, actor_id="A-01")
        await flow.dispatcher.run_pass("demo")
        await env.until(lambda: any("rename the flag" in p for p in prompts(env)), 10, "the note")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_note_is_gone_once_the_builder_is_done(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        env.mgr.flow = flow
        await env.mgr.kill_all()
        await flow._send_back("demo", tid, NOTE)
        tasks.transition(env.conn, env.bus, "demo", tid, "review", actor_id="human")
        tasks.transition(env.conn, env.bus, "demo", tid, "building", actor_id="human")
        with stops.by_person():
            await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        assert not any("rename the flag" in p for p in prompts(env))
        await env.mgr.stop_all()

    asyncio.run(go())


@pytest.mark.parametrize("how", ["pause", "kill"])
def test_a_verdict_with_a_challenge_and_no_live_analyst_waits_for_the_human(env, how):  # noqa: F811
    hang(env)
    project = dict(env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    for role, _ in discovery.CHALLENGES.values():
        discovery.write_challenge(env.conn, env.bus, project, role, "t", "ok", actor_id="A-01")

    async def go():
        flow = flow_of(env)
        env.mgr.flow = flow
        if how == "pause":
            pause(env)
        else:
            await env.mgr.kill_all()
        await flow._start_verdict("demo")

    asyncio.run(go())
    assert env.q("SELECT lead_silent FROM discovery WHERE project_id = 'demo'")[0]["lead_silent"] == 1


def test_a_challenge_no_agent_can_take_is_still_a_failed_step(env):  # noqa: F811
    hang(env)
    project = dict(env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    for role, _ in discovery.CHALLENGES.values():
        discovery.write_challenge(env.conn, env.bus, project, role, "t", "ok", actor_id="A-01")
    env.conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'analyst'")
    env.conn.commit()

    async def go():
        with pytest.raises(GateError) as refused:
            await flow_of(env)._start_verdict("demo")
        assert refused.value.code == "NO_AGENT"

    asyncio.run(go())


def test_a_persons_pass_during_a_kill_starts_the_ready_task(env):  # noqa: F811
    hang(env)
    env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await env.mgr.kill_all()
        assert (await flow.dispatcher.run_pass("demo"))["started"] == []
        with stops.by_person():
            assert (await flow.dispatcher.run_pass("demo"))["started"]
        await env.mgr.stop_all()

    asyncio.run(go())


def test_what_is_still_held_stays_held_after_another_lift(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")
    with env.mgr._db() as c:
        assert acceptance.claim(c, "demo", "R-1")
        c.commit()

    async def go():
        flow = flow_of(env)
        env.mgr.flow = flow
        await env.mgr.kill_all()
        with flow.conn() as c:
            flow.scenarios_rejected(c, {"project_id": "demo", "payload": {"item_id": "R-1"}, "decision_note": "more"})
        await env.until(lambda: env.q("SELECT 1 FROM held_step"), 10, "the note is kept")
        with stops.by_person():
            await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: not flow.background, 10, "the replay")
        assert env.q("SELECT step FROM held_step")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_persons_start_of_a_stopped_worker_makes_what_its_stop_refused(env):  # noqa: F811
    hang(env)
    with env.mgr._db() as c:
        assert acceptance.claim(c, "demo", "R-1")
        c.commit()

    async def go():
        flow = flow_of(env)
        env.mgr.flow = flow
        with stops.by_person():
            first = await flow._start("demo", "po-agent", "write")
        await env.settle()
        await env.mgr.stop("demo", first["id"])
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        with flow.conn() as c:
            flow.scenarios_rejected(c, {"project_id": "demo", "payload": {"item_id": "R-1"}, "decision_note": "more"})
        await env.until(lambda: env.q("SELECT 1 FROM held_step"), 10, "the note is kept")
        with stops.by_person():
            await flow._start("demo", "po-agent", "write")
        await env.until(lambda: not env.q("SELECT 1 FROM held_step"), 10, "nothing is left held")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_resume_run_of_a_builder_leaves_a_stuck_review_as_it_is(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        await env.mgr.stop("demo", first["id"], by_moshpit=True)
        await env.until(lambda: env.run(first["id"])["status"] == "interrupted")
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        await flow.review_step_failed("demo", tid, "TEST_FAILURES", "tests failed")
        assert task(env, tid)["status"] == "stuck"
        await env.mgr.resume_run("demo", first["id"], manual=True)
        await env.settle()
        assert task(env, tid)["status"] == "stuck"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_lead_stopped_in_its_restart_wait_keeps_nothing_to_restart_it(env):  # noqa: F811
    crash_then_hang(env)

    async def go():
        lead = wire(env, backoff=0.3)
        env.mgr.flow = flow_of(env)
        await lead.ensure("demo")
        await env.until(lambda: env.run(LEAD_RUN)["status"] == "failed")
        await env.mgr.kill_all()
        await env.until(lambda: audited(env, "did not restart lead"))

    asyncio.run(go())
    assert env.q("SELECT * FROM held_step") == []


def test_resume_run_carries_the_kept_note(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        env.mgr.flow = flow
        await env.mgr.stop("demo", run["id"])
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        await flow._send_back("demo", tid, NOTE)
        await env.mgr.resume_run("demo", run["id"], manual=True)
        await env.until(lambda: any("rename the flag" in p for p in prompts(env)), 10, "the note")
        await env.mgr.stop_all()

    asyncio.run(go())


@pytest.mark.parametrize("back", ["resume run", "the lead restarts it"])
def test_a_merge_rejected_after_a_kill_set_the_task_aside_keeps_the_note(env, back):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        run = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        env.conn.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        env.conn.commit()
        env.mgr.flow = flow
        await env.mgr.kill_all()
        await env.until(lambda: env.run(run["id"])["status"] == "interrupted")
        with flow.conn() as c:
            flow.merge_rejected(c, {"id": "AP-1", "project_id": "demo", "task_id": tid,
                                    "decision_note": "rename the flag"})
        if back == "resume run":
            await env.mgr.resume_run("demo", run["id"], manual=True)
        else:
            await wire(env).ensure("demo", manual=True)
            await flow.restart_stopped("demo", tid, actor_id="A-01")
            await flow.dispatcher.run_pass("demo")
        await env.until(lambda: any("rename the flag" in p for p in prompts(env)), 10, "the note")
        assert task(env, tid)["status"] == "building"
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_resumed_reviewer_is_not_told_what_the_builder_was(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        env.mgr.flow = flow
        review = await flow.start_review("demo", tid)
        await env.settle()
        await env.mgr.stop("demo", review["id"], by_moshpit=True)
        await env.until(lambda: env.run(review["id"])["status"] == "interrupted")
        env.conn.execute("INSERT INTO builder_note (project_id, task_id, note) VALUES ('demo', ?, ?)", (tid, NOTE))
        env.conn.commit()
        await env.mgr.resume_run("demo", review["id"], manual=True)
        await env.settle()
        assert not any("rename the flag" in p for p in prompts(env))
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_merge_rejected_on_a_task_stuck_for_another_reason_keeps_nothing(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        await flow.review_step_failed("demo", tid, "TEST_FAILURES", "tests failed")
        with flow.conn() as c:
            assert flow.merge_rejected(c, {"id": "AP-1", "project_id": "demo", "task_id": tid,
                                           "decision_note": "rename the flag"}) == {}
            c.commit()

    asyncio.run(go())
    assert env.q("SELECT * FROM builder_note") == []


def test_a_merge_rejected_over_http_after_a_kill_keeps_the_note(build_flow):  # noqa: F811
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])
        await asyncio.Event().wait()  # still live when the merge gate opens

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "the review")
    f.until(lambda: f.approvals("merge") or f.post(f"/tasks/{tid}/merge-request").status_code == 201, "the merge gate")
    gate = f.approvals("merge")[0]
    assert f.c.post("/v1/stop-all").status_code == 200
    f.until(lambda: f.task(tid)["status"] == "stuck", "set aside")
    out = f.ok(f.decide(gate["id"], "reject", note="rename the flag"))
    assert out["effects"] == {"kept_for": tid}
    assert "rename the flag" in f.sql("SELECT note FROM builder_note")[0]["note"]
    assert f.sql("SELECT status_before_stuck FROM task WHERE id = ?", tid)[0]["status_before_stuck"] == "building"


@pytest.mark.parametrize("when", ["queued", "starting"])
def test_a_reviewer_stopped_before_it_is_up_leaves_a_review_that_can_be_retried(env, when):  # noqa: F811
    hang(env)
    set_command(env.conn, "test", "true")
    tid = env.task("one", "ready")
    agent = env.q("SELECT * FROM agent WHERE project_id = 'demo' AND role_id = 'reviewer' ORDER BY id LIMIT 1")[0]
    up, gate, real_check = asyncio.Event(), asyncio.Event(), env.mgr.adapter.check

    async def slow_check(seat):
        up.set()
        await gate.wait()
        return await real_check(seat)

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        env.mgr.flow = flow
        starter = None
        if when == "queued":
            key = env.mgr._seat_key(env.conn, agent)
            env.mgr.seats[key] = {"windows": {}, "paused_until": time.time() + 9999}
            await flow.start_review("demo", tid)
        else:
            env.mgr.auth_check, env.mgr.adapter.check = True, slow_check
            starter = asyncio.create_task(flow.start_review("demo", tid))
            await env.until(up.is_set, what="the reviewer is starting")
        await env.mgr.stop("demo", f"{agent['id']}.1")
        gate.set()
        if starter:
            with pytest.raises(GateError):
                await starter
        await env.until(lambda: task(env, tid)["status"] == "stuck", what="the review step failed")
        env.mgr.seats.clear()
        env.mgr.auth_check, env.mgr.adapter.check = False, real_check
        with stops.by_person():
            assert (await flow.retry_review("demo", tid))["status"] == "review"
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE agent_id = ?", agent["id"]), 10, "a reviewer runs")
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_stopped_successor_leaves_the_review_of_the_run_it_would_replace(env):  # noqa: F811
    hang(env)
    tid = env.task("one", "ready")

    async def go():
        flow = flow_of(env)
        await in_review(env, tid)
        env.mgr.flow = flow
        first = await flow.start_review("demo", tid)
        live = env.mgr.live[("demo", first["id"])]
        env.mgr.queue.append(replace(live.entry, run_id="next", predecessor=first["id"]))
        await env.mgr.stop("demo", "next")
        await env.until(lambda: not flow.background)
        assert task(env, tid)["status"] == "review"
        await env.mgr.stop_all()

    asyncio.run(go())
