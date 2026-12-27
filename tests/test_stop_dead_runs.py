"""A stop must never leave a run shown as running: the DB can say `running` while the run manager holds no entry
for it and no process exists. Per-run stop and kill the amps end such a run (the row goes interrupted with
exit_reason stopped, the agent pauses saying so, a building task is left alone); a queued or starting run takes
the stop and ends, and a second stop of the same dead run gives the normal not-active
error."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from moshpit import db
from moshpit.runs.manager import RunError, RunManager
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import AuthStatus
from tests.conftest import init_repo
from tests.run_env import Env
from tests.test_runs import finish_behavior, hang_behavior, run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def dead_run(e, project, rid, agent, status="running"):
    """A run row the DB says is running while the manager holds no entry and no process exists: what a run is left
    in when its process died without the row being settled."""
    e.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                   " VALUES (?, ?, ?, ?, 'build', ?, ?, ?)",
                   (project, rid, f"u-{project}-{rid}", agent, status, db.now(), db.now()))
    e.conn.commit()


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# a dead run: per-run stop ends it and releases the agent -------------------------------------------

def test_stop_ends_a_run_with_no_process(env):
    e = env
    tid = e.task()
    e.conn.execute("UPDATE agent SET status = 'running', task_id = ? WHERE project_id='demo' AND id='A-05'", (tid,))
    e.conn.commit()
    dead_run(e, "demo", "A-05.1", "A-05")

    async def go():
        q = e.bus.subscribe()
        await e.mgr.stop("demo", "A-05.1")
        await e.settle()  # the bus delivers through call_soon: give the event a turn to arrive
        return drain(q)

    out = run(go())
    row = e.run("A-05.1")
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    agent = e.agent("A-05")
    assert agent["status"] == "paused"  # the agent is released: it runs nothing any more
    assert "no process" in agent["step"]  # the step says the run was stopped with no process
    said = [ev for ev in out if ev.get("kind") == "agent" and ev.get("agent_id") == "A-05"]
    assert said and said[-1]["fields"]["status"] == "paused"  # the pause is said on the bus, as a normal stop says it

def test_a_stop_with_no_bus_still_ends_the_dead_run(env):
    e = env
    dead_run(e, "demo", "A-05.1", "A-05")
    quiet = RunManager(e.mgr.db_path, None, e.mgr.adapter, e.mgr.gate, e.mgr.data_dir)  # a bus is optional

    run(quiet.stop("demo", "A-05.1"))
    row = e.run("A-05.1")
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    assert e.agent("A-05")["status"] == "paused"  # the agent is released even with no bus to say it on


# a second stop of the same run: the normal not-active error ---------------------------------------

def test_a_second_stop_gives_the_not_active_error(env):
    e = env
    dead_run(e, "demo", "A-05.1", "A-05")

    async def go():
        await e.mgr.stop("demo", "A-05.1")
        with pytest.raises(RunError) as err:
            await e.mgr.stop("demo", "A-05.1")
        return err.value

    err = run(go())
    assert (err.status, err.code) == (409, "RUN_NOT_ACTIVE")


def test_an_unknown_or_already_ended_run_keeps_the_error(env):
    e = env
    dead_run(e, "demo", "A-05.1", "A-05", status="finished")

    async def go():
        with pytest.raises(RunError) as unknown:
            await e.mgr.stop("demo", "A-99.9")  # no row at all
        with pytest.raises(RunError) as ended:
            await e.mgr.stop("demo", "A-05.1")  # the row already ended
        return unknown.value, ended.value

    unknown, ended = run(go())
    assert (unknown.status, unknown.code) == (409, "RUN_NOT_ACTIVE")
    assert (ended.status, ended.code) == (409, "RUN_NOT_ACTIVE")


# kill the amps: every dead run of every project is ended and listed -------------------------------

def test_kill_all_ends_dead_runs_of_every_project_and_lists_them(env, tmp_path):
    e = env
    repo2 = init_repo(tmp_path / "repo2")
    write_template(repo2, "Demo2", "demo2")
    sync_project(e.conn, repo2)
    other = e.q("SELECT id FROM agent WHERE project_id='demo2' ORDER BY id LIMIT 1")[0]["id"]
    dead_run(e, "demo", "A-05.1", "A-05")
    dead_run(e, "demo2", f"{other}.1", other)

    res = run(e.mgr.kill_all())
    assert sorted((d["project_id"], d["run_id"]) for d in res["stopped"]) == \
        sorted([("demo", "A-05.1"), ("demo2", f"{other}.1")])
    for project, rid in (("demo", "A-05.1"), ("demo2", f"{other}.1")):
        row = e.q("SELECT status, exit_reason, ended_at FROM run WHERE project_id=? AND id=?", project, rid)[0]
        assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    assert e.agent("A-05")["status"] == "paused"
    assert e.q("SELECT status FROM agent WHERE project_id='demo2' AND id=?", other)[0]["status"] == "paused"


# a queued run and a starting run are not dead runs: they keep their behaviour ---------------------

def test_kill_all_drops_a_queued_run_without_making_a_row(env):
    e = env
    e.mgr.seats["default"] = {"windows": {}, "paused_until": e.now + 9999}  # the seat holds the run back: it queues
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        return r, await e.mgr.kill_all()

    r, res = run(go())
    assert res["stopped"] == []
    assert res["dropped_from_queue"] == [{"project_id": "demo", "run_id": r["id"]}]
    assert not e.q("SELECT 1 AS x FROM run WHERE project_id='demo' AND id=?", r["id"])  # no row was ever made


# a queued run id in one project does not block a dead run with the same id in another ---------------

def test_a_queued_run_id_in_another_project_does_not_block_a_dead_run(env, tmp_path):
    """Queued runs have no row: the queued id of one project must not keep the error for a dead run with the
    same id in another. Per-run stop ends it; kill_all lists and ends it too."""
    e = env
    repo2 = init_repo(tmp_path / "repo2")
    write_template(repo2, "Demo2", "demo2")
    sync_project(e.conn, repo2)
    other = e.q("SELECT id FROM agent WHERE project_id='demo2' ORDER BY id LIMIT 1")[0]["id"]
    e.mgr.seats["default"] = {"windows": {}, "paused_until": e.now + 9999}  # the seat holds the run back: it queues
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"  # its id has no row in any project
        dead_run(e, "demo2", r["id"], other)  # a dead run with the same id in the other project
        await e.mgr.stop("demo2", r["id"])
        row = e.q("SELECT status, exit_reason, ended_at FROM run WHERE project_id='demo2' AND id=?", r["id"])[0]
        agent = e.q("SELECT status FROM agent WHERE project_id='demo2' AND id=?", other)[0]
        queued = len(e.mgr.queue) == 1  # the queued run of demo is untouched by the other project's stop
        e.conn.execute("UPDATE run SET status='running', exit_reason=NULL, ended_at=NULL"
                       " WHERE project_id='demo2' AND id=?", (r["id"],))  # another dead run with the same id
        e.conn.commit()
        res = await e.mgr.kill_all()
        return r, row, agent, queued, res

    r, row, agent, queued, res = run(go())
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    assert agent["status"] == "paused"  # the dead run's own agent is released
    assert queued
    assert {"project_id": "demo2", "run_id": r["id"]} in res["stopped"]
    assert res["dropped_from_queue"] == [{"project_id": "demo", "run_id": r["id"]}]


def test_a_settled_row_with_the_same_id_in_another_project_does_not_hide_a_dead_run(env, tmp_path):
    """Run ids embed the agent id, so two projects hold the same ids. A stop ends the dead run of its own project
    even when another project holds a settled row with the same id: the row lookup is scoped to (project, id)."""
    e = env
    repo2 = init_repo(tmp_path / "repo2")
    write_template(repo2, "Demo2", "demo2")
    sync_project(e.conn, repo2)
    dead_run(e, "demo", "A-05.1", "A-05", status="finished")  # settled in demo, the row that comes first
    dead_run(e, "demo2", "A-05.1", "A-05")  # a dead run with the same id in the other project

    run(e.mgr.stop("demo2", "A-05.1"))
    row = e.q("SELECT status, exit_reason FROM run WHERE project_id='demo2' AND id='A-05.1'")[0]
    settled = e.q("SELECT status FROM run WHERE project_id='demo' AND id='A-05.1'")[0]
    agent = e.q("SELECT status FROM agent WHERE project_id='demo2' AND id='A-05'")[0]
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped"  # demo2's dead row is ended
    assert settled["status"] == "finished"  # demo's settled row is untouched
    assert agent["status"] == "paused"  # demo2's own agent is released


def test_a_starting_run_takes_the_stop_and_ends_once_up(env):
    """A starting run is not a dead run: its row is not ended under it. The stop is taken and remembered."""
    e = env
    tid = e.task()
    up, gate = asyncio.Event(), asyncio.Event()
    real_start = e.mgr.adapter.start

    async def slow_start(spec):  # the worker boundary: the process is not up yet, the run sits in live without one
        up.set()
        await gate.wait()
        return await real_start(spec)

    e.mgr.adapter.start = slow_start
    e.sdk.behavior = hang_behavior()  # only the stop can end it

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the start is under way")
        await e.mgr.stop("demo", "A-05.1")
        held = e.run("A-05.1")["status"]
        gate.set()
        await starter
        await e.until(lambda: e.run("A-05.1")["status"] != "running", what="the run ends")
        return held

    held = run(go())
    assert held == "running"  # the row is left to the run itself while it starts
    row = e.run("A-05.1")
    assert (row["status"], row["exit_reason"]) == ("interrupted", "stopped")
    assert e.q("SELECT work FROM stop_work WHERE project_id='demo'")[0]["work"] == tid


@pytest.mark.parametrize("who", ["worker", "lead", "analyst"])
def test_a_stop_before_the_run_has_a_row_refuses_the_start(env, who):
    """The start still waits for its seat check: no row and no live entry yet. The stop is kept and no worker starts.
    The same run id in another project is not touched."""
    e = env
    tid = e.task()
    agent, rid = {"worker": ("A-05", "A-05.1"), "lead": ("A-01", "A-01.1"), "analyst": ("A-02", "A-02.1")}[who]
    up, gate = asyncio.Event(), asyncio.Event()
    real_check, started = e.mgr.adapter.check, []

    async def slow_check(seat):
        up.set()
        await gate.wait()
        return await real_check(seat)

    async def no_start(spec):
        started.append(spec.run_id)
        raise AssertionError("a stopped start must not reach the worker")

    e.mgr.auth_check, e.mgr.adapter.check, e.mgr.adapter.start = True, slow_check, no_start

    async def go():
        starter = asyncio.create_task(
            e.mgr.start_run("demo", agent, tid) if who == "worker" else
            e.mgr.start_lead("demo", manual=True) if who == "lead" else
            e.mgr.start_phase_run("demo", agent, "look around", actor_id="human"))
        await e.until(up.is_set, what="the start is under way")
        with pytest.raises(RunError):
            await e.mgr.stop("demo2", rid)
        await e.mgr.stop("demo", rid)
        gate.set()
        with pytest.raises(RunError) as err:
            await starter
        return err.value

    err = run(go())
    assert (err.status, err.code) == (409, "START_STOPPED")
    assert not started and not e.q("SELECT id FROM run WHERE project_id='demo'")
    if who != "lead":
        work = tid if who == "worker" else agent
        assert e.q("SELECT work FROM stop_work WHERE project_id='demo'")[0]["work"] == work
    else:
        assert e.q("SELECT scope FROM start_stop WHERE project_id='demo'")[0]["scope"] == "lead"


@pytest.mark.parametrize("by", ["moshpit", "unsaved"])
def test_a_starting_run_is_stopped_also_when_no_stop_is_stored(env, monkeypatch, by):
    """By moshpit nothing is held afterwards. A person's stop that cannot be saved still stops the start."""
    e = env
    tid = e.task()
    up, gate = asyncio.Event(), asyncio.Event()

    async def slow_check(seat):
        up.set()
        await gate.wait()
        return AuthStatus(True, "ok")

    def locked(*a):
        raise sqlite3.OperationalError("database is locked")

    e.mgr.auth_check, e.mgr.adapter.check = True, slow_check
    if by == "unsaved":
        monkeypatch.setattr(e.mgr, "_note_stop", locked)

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the start is under way")
        if by == "unsaved":
            with pytest.raises(sqlite3.OperationalError):
                await e.mgr.stop("demo", "A-05.1")
        else:
            await e.mgr.stop("demo", "A-05.1", by_moshpit=True)
        gate.set()
        with pytest.raises(RunError):
            await starter

    run(go())
    assert not e.q("SELECT id FROM run WHERE project_id='demo'") and not e.q("SELECT work FROM stop_work")


# a task that was building on the agent is left alone, as recover leaves it ------------------------

def test_a_building_task_is_left_alone(env):
    e = env
    tid = e.task()
    e.conn.execute("UPDATE task SET status = 'building', agent_id = 'A-05' WHERE project_id='demo' AND id=?", (tid,))
    e.conn.execute("UPDATE agent SET status = 'running', task_id = ? WHERE project_id='demo' AND id='A-05'", (tid,))
    e.conn.commit()
    dead_run(e, "demo", "A-05.1", "A-05")

    run(e.mgr.stop("demo", "A-05.1"))
    task = e.q("SELECT status FROM task WHERE project_id='demo' AND id=?", tid)[0]
    assert task["status"] == "building"  # left as it is, as recover leaves it: the lead decides
    agent = e.agent("A-05")
    assert agent["status"] == "paused" and tid in agent["step"]  # the step names the task, as recover's does


# a dead run ends its row but leaves an agent that has another live or queued run -------------------

def test_a_dead_run_leaves_an_agent_that_has_another_live_run(env, tmp_path):
    """The agent runs A-05.1: ending the dead row of A-05.2 must not pause it and must not say a pause. The busy
    check is per project: a dead run in another project under the same agent id is ended and its agent released."""
    e = env
    repo2 = init_repo(tmp_path / "repo2")
    write_template(repo2, "Demo2", "demo2")
    sync_project(e.conn, repo2)
    e.sdk.behavior = hang_behavior()
    tid = e.task()

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.agent("A-05")["status"] == "running", what="the live run is on its agent")
        before = e.agent("A-05")
        dead_run(e, "demo", "A-05.2", "A-05")  # the DB says running; no process is behind it
        q = e.bus.subscribe()
        await e.mgr.stop("demo", "A-05.2")
        await e.settle()  # the bus delivers through call_soon: give the event a turn to arrive
        said = [ev for ev in drain(q) if ev.get("kind") == "agent"]
        row, agent = e.run("A-05.2"), e.agent("A-05")
        dead_run(e, "demo2", "A-05.2", "A-05")  # demo2 holds the same agent id: busy is judged per project
        await e.mgr.stop("demo2", "A-05.2")
        cross = e.q("SELECT status FROM agent WHERE project_id='demo2' AND id='A-05'")[0]
        demo_row = e.q("SELECT status FROM run WHERE project_id='demo' AND id='A-05.1'")[0]
        await e.mgr.stop("demo", "A-05.1")  # cleanup: end the live run
        await e.until(lambda: not e.mgr.live, what="the live run ends")
        return before, row, agent, said, cross, demo_row

    before, row, agent, said, cross, demo_row = run(go())
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    assert agent["status"] == before["status"] and agent["step"] == before["step"]  # the agent is left as it is
    assert before["status"] == "running"  # it runs A-05.1: the dead row's end does not pause it
    assert not any(ev.get("fields", {}).get("status") == "paused" for ev in said)  # no pause is said on the bus
    assert cross["status"] == "paused"  # demo2's A-05 runs nothing of its own: the dead row ends and it is released
    assert demo_row["status"] == "running"  # demo's live run is untouched by the other project's stop


def test_a_dead_run_leaves_an_agent_with_a_queued_run(env, tmp_path):
    """The agent keeps its queued start: ending the dead row of A-05.2 must not pause it. The busy check is per
    project: a dead run in another project under the same agent id is ended and its agent released."""
    e = env
    repo2 = init_repo(tmp_path / "repo2")
    write_template(repo2, "Demo2", "demo2")
    sync_project(e.conn, repo2)
    e.mgr.seats["default"] = {"windows": {}, "paused_until": e.now + 9999}  # the seat holds the run back: it queues
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        before = e.agent("A-05")
        dead_run(e, "demo", "A-05.2", "A-05")  # a dead row for the same agent
        await e.mgr.stop("demo", "A-05.2")
        dead_run(e, "demo2", "A-05.2", "A-05")  # demo2 holds the same agent id: busy is judged per project
        await e.mgr.stop("demo2", "A-05.2")
        cross = e.q("SELECT status FROM agent WHERE project_id='demo2' AND id='A-05'")[0]
        return r, before, e.run("A-05.2"), e.agent("A-05"), len(e.mgr.queue), cross

    r, before, row, agent, queued, cross = run(go())
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    assert agent["status"] == before["status"] and agent["step"] == before["step"]  # the agent is left as it is
    assert agent["status"] == "starting" and agent["step"] == "queued"  # its queued start survives the dead row
    assert queued == 1
    assert cross["status"] == "paused"  # demo2's A-05 runs nothing of its own: demo's queued run does not make it busy


# a finishing run is not a dead run: a stop in the finish-retry window keeps its error -------------

def test_a_stop_during_the_finish_retry_does_not_end_the_finishing_run(env, monkeypatch):
    """A finishing run leaves live before its row is written: a stop that lands in the DB-busy retry window must
    keep the not-active error, not end the run as dead — the finish retry writes the row itself."""
    import sqlite3
    e = env
    e.sdk.behavior = finish_behavior()
    tid = e.task()
    e.mgr.db_retry_s = 0.5  # the retry sleep: the window a stop can land in
    real, fails = e.mgr._set_run, {"n": 0}

    def flaky(pid, rid, **fields):  # the database boundary: the finish's row write fails once as if the db was busy
        if rid == "A-05.1" and "status" in fields and fails["n"] < 1:
            fails["n"] += 1
            raise sqlite3.OperationalError("database is locked")
        return real(pid, rid, **fields)

    monkeypatch.setattr(e.mgr, "_set_run", flaky)

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: ("demo", "A-05.1") not in e.mgr.live and e.run("A-05.1")["status"] == "running",
                      what="the finishing run is out of live with its row still running")
        with pytest.raises(RunError) as err:
            await e.mgr.stop("demo", "A-05.1")  # the run is finishing, not dead: keep today's error
        res = await e.mgr.kill_all()  # the dead scan of kill the amps skips it too
        await e.until(lambda: e.run("A-05.1")["status"] != "running", what="the finish retry writes the row")
        return err.value, res

    err, res = run(go())
    assert (err.status, err.code) == (409, "RUN_NOT_ACTIVE")
    assert res["stopped"] == []
    row = e.run("A-05.1")
    assert row["status"] == "finished" and row["exit_reason"] == "completed"
    assert e.agent("A-05")["status"] == "done"  # the finish settled the agent; no dead-run pause
    assert fails["n"] == 1  # the retry window this test exercised is the one the finding describes


# a finish that gave up its ten attempts: the row is left running, and a stop ends it as a dead run --

def test_a_run_whose_finish_gave_up_can_still_be_stopped(env, monkeypatch):
    """The finish's row writes all fail: ten attempts, then the retry loop gives up and the run leaves the finishing
    set with its row still running. A stop then ends it as a dead run — not the 409 of a run that is still
    finishing: the discard in _finish's finally is what lets the stop through."""
    import sqlite3
    e = env
    e.sdk.behavior = finish_behavior()
    tid = e.task()
    e.mgr.db_retry_s = 0  # no real-time sleep: the ten attempts and the give-up pass in one burst of the event loop
    real, fails = e.mgr._set_run, {"n": 0}

    def flaky(pid, rid, **fields):  # the database boundary: every finish row write fails as if the db was busy
        if rid == "A-05.1" and "status" in fields:
            fails["n"] += 1
            raise sqlite3.OperationalError("database is locked")
        return real(pid, rid, **fields)

    monkeypatch.setattr(e.mgr, "_set_run", flaky)

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: fails["n"] >= 10, what="the finish gave up its ten attempts")
        await e.settle()  # the give-up runs to its end in the event loop: the run is out of the finishing set
        await e.mgr.stop("demo", "A-05.1")  # a dead run now: the stop ends it instead of keeping the 409

    run(go())
    assert fails["n"] == 10  # the retry loop tried ten times: only the finish writes the run's status
    row = e.run("A-05.1")
    assert row["status"] == "interrupted" and row["exit_reason"] == "stopped" and row["ended_at"]
    agent = e.agent("A-05")
    assert agent["status"] == "paused"  # the agent is released: it runs nothing any more
    assert "no process" in agent["step"]  # the step says the run was stopped with no process


def queued_run(e):
    """A worker's run that waits because its seat is paused. Returns its task id."""
    tid = e.task()
    e.mgr.seats[e.mgr._seat_key(e.conn, e.agent("A-05"))] = {"windows": {}, "paused_until": e.now + 9999}
    return tid


def assert_ready_and_held(e, tid):
    """The task is ready again and held: nothing starts it by itself, a person can."""
    task = e.q("SELECT status, agent_id FROM task WHERE project_id='demo' AND id=?", tid)[0]
    assert (task["status"], task["agent_id"]) == ("ready", None)
    assert e.q("SELECT work FROM stop_work WHERE project_id='demo'")[0]["work"] == tid
    assert not e.q("SELECT id FROM run WHERE project_id='demo'") and not e.mgr.queue

    async def again():
        with pytest.raises(RunError) as err:
            await e.mgr.start_run("demo", "A-05", tid)
        assert err.value.code == "START_STOPPED"
        e.sdk.behavior = hang_behavior()
        await e.mgr.start_run("demo", "A-05", tid, manual=True)
        await e.until(lambda: e.agent("A-05")["status"] == "running", what="a person's start runs")
        await e.mgr.stop_all()

    run(again())


def test_a_stop_of_a_queued_run_takes_it_out_of_the_queue(env):
    e = env
    tid = queued_run(e)

    async def go():
        assert (await e.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        with pytest.raises(RunError):
            await e.mgr.stop("demo2", "A-05.1")  # the same id in another project
        await e.mgr.stop("demo", "A-05.1")

    run(go())
    assert e.agent("A-05")["status"] == "paused"
    e.mgr.seats.clear()
    assert_ready_and_held(e, tid)


@pytest.mark.parametrize("status,owner", [("review", "A-05"), ("building", "A-06")], ids=["in review", "another agent's"])
def test_only_a_building_task_goes_back_to_ready(env, status, owner):
    e = env
    tid = queued_run(e)

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        e.conn.execute("UPDATE task SET status = ?, agent_id = ? WHERE id = ?", (status, owner, tid))
        e.conn.commit()
        e.mgr.flow = SimpleNamespace(on_review_run_ended=lambda *a: told.append(a))  # a builder is no reviewer
        await e.mgr.stop("demo", "A-05.1")

    told = []
    run(go())
    assert not told
    task = e.q("SELECT status, agent_id FROM task WHERE id = ?", tid)[0]
    assert (task["status"], task["agent_id"]) == (status, owner)


def test_a_queued_reviewer_is_stopped_also_with_no_flow(env):
    e = env
    tid = e.task("one", "review")
    agent = e.q("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'reviewer' ORDER BY id LIMIT 1")[0]["id"]
    e.mgr.seats[e.mgr._seat_key(e.conn, e.agent(agent))] = {"windows": {}, "paused_until": e.now + 9999}

    async def go():
        assert (await e.mgr.start_run("demo", agent, tid))["state"] == "queued"
        assert e.mgr.flow is None
        await e.mgr.stop("demo", f"{agent}.1")

    run(go())
    assert not e.mgr.queue


def test_a_queued_run_stopped_on_its_way_out_of_the_queue_leaves_its_task_ready(env):
    e = env
    tid = queued_run(e)
    up, gate = asyncio.Event(), asyncio.Event()
    real_check = e.mgr.adapter.check

    async def slow_check(seat):
        up.set()
        await gate.wait()
        return await real_check(seat)

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        e.mgr.seats.clear()
        e.mgr.auth_check, e.mgr.adapter.check = True, slow_check
        drain = asyncio.create_task(e.mgr.wake_queue())
        await e.until(up.is_set, what="the start left the queue")
        await e.mgr.stop("demo", "A-05.1")
        gate.set()
        await drain
        e.mgr.auth_check, e.mgr.adapter.check = False, real_check

    run(go())
    assert_ready_and_held(e, tid)


def test_a_stop_of_a_queued_lead_holds_the_lead(env):
    e = env
    e.mgr.seats[e.mgr._seat_key(e.conn, e.agent("A-01"))] = {"windows": {}, "paused_until": e.now + 9999}
    gone = []
    e.mgr.lead_gone_hook = lambda pid, **how: gone.append((pid, how))

    async def go():
        assert (await e.mgr.start_lead("demo", manual=True))["state"] == "queued"
        await e.mgr.stop("demo", "A-01.1")

    run(go())
    assert not e.mgr.queue and gone == [("demo", {"stopped": True, "dropped": True})]
    assert e.q("SELECT scope FROM start_stop WHERE project_id='demo'")[0]["scope"] == "lead"
