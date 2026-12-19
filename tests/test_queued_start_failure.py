"""A start that fails must not leave its task in `building` with no run behind it.

Transitions covered (task state machine, see gates/tasks.py):
  ready -> building   a start takes the task            (two starts for one task: one is refused)
  building -> stuck   a start fails (queued or not)     (one test per failure point)
  building -> stuck   moshpit restarts, queued start lost
  stuck -> ready      the retry; a later start works
A crash after the agent spoke is not a failed start: the task stays building (positive control).
"""

import asyncio

import pytest

from moshpit.gates import tasks as gate_tasks
from moshpit.runs.manager import RunError
from tests.fakes import init_msg, result_msg, text_msg
from tests.run_env import Env


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.conn.execute("UPDATE project SET max_parallel_agents = 1")
    e.conn.commit()
    yield e
    e.close()


def hang_behavior():
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)
    return behavior


def finish_behavior():
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("working")
        await client.options.mcp_servers["moshpit"]["tools"].done("all done", ["abc123"])
        yield result_msg()
    return behavior


def task_row(env, tid):
    return env.q("SELECT * FROM task WHERE project_id='demo' AND id=?", tid)[0]


def status_notes(env, tid):
    import json
    return [json.loads(r["detail"]) for r in env.q(
        "SELECT detail FROM audit_event WHERE project_id='demo' AND object_id=? AND action='changed task status'"
        " ORDER BY rowid", tid)]


async def queue_behind_holder(env, tid, agent="A-05"):
    """A-06 holds the only slot; `agent` is queued for `tid`."""
    env.sdk.behavior = hang_behavior()
    await env.mgr.start_run("demo", "A-06", env.task("holder"))
    queued = await env.mgr.start_run("demo", agent, tid)
    assert queued["state"] == "queued" and task_row(env, tid)["status"] == "building"


async def free_the_slot(env, holder_run="A-06.1"):
    await env.mgr.stop("demo", holder_run)
    await env.until(lambda: not env.mgr.live and not env.mgr.queue and not env.mgr._launching, what="drained")
    await env.settle()


def assert_failed_start(env, tid, rid, agent, reason):
    t = task_row(env, tid)
    assert t["status"] == "stuck", t["status"]
    notes = [n for n in status_notes(env, tid) if n["to"] == "stuck"]
    assert notes and reason in (notes[-1]["note"] or "")  # the reason is on the task's history
    r = env.run(rid)
    assert r["status"] == "failed" and r["exit_reason"] in ("start", "crashed") and r["ended_at"]
    assert env.agent(agent)["status"] == "failed"
    assert not env.mgr.live and not env.mgr.queue and env.mgr._launching == 0  # the slot is free


async def later_start_works(env, tid, agent):
    gate_tasks.transition(env.conn, env.bus, "demo", tid, "ready", actor_id="t")  # the retry
    env.sdk.behavior = finish_behavior()
    r = await env.mgr.start_run("demo", agent, tid)
    assert r["state"] in ("running", "queued")
    await env.until(lambda: env.run(r["id"])["status"] == "finished", what="finished")
    assert task_row(env, tid)["status"] == "review"  # the worker called its done tool


# one test per failure point of a queued start -------------------------------------------------

def test_failure_before_connect_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        def boom(*a, **k):
            raise RuntimeError("seat lookup exploded")

        real = env.mgr._seat
        monkeypatch.setattr(env.mgr, "_seat", boom)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "RuntimeError")
        monkeypatch.setattr(env.mgr, "_seat", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_connect_raising_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        async def refuse(spec):
            raise ConnectionError("CLI wrapper refused the connection")

        real = env.mgr.adapter.start
        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "ConnectionError")
        monkeypatch.setattr(env.mgr.adapter, "start", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_failure_after_connect_before_the_first_message_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        real = env.mgr.adapter.events

        async def silent_death(handle):
            raise OSError("stream closed before the first message")
            yield  # pragma: no cover

        monkeypatch.setattr(env.mgr.adapter, "events", silent_death)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "OSError")
        monkeypatch.setattr(env.mgr.adapter, "events", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_slot_is_released_while_the_start_fails_and_the_next_queued_run_starts(env, monkeypatch):
    t1, t2 = env.task("first"), env.task("second")

    async def go():
        await queue_behind_holder(env, t1, "A-05")
        await env.mgr.start_run("demo", "A-04", t2)  # queued behind the first
        real = env.mgr.adapter.start
        calls = []

        async def flaky(spec):
            calls.append(spec.agent_id)
            if spec.agent_id == "A-05":
                raise ConnectionError("refused")
            return await real(spec)

        monkeypatch.setattr(env.mgr.adapter, "start", flaky)
        env.sdk.behavior = hang_behavior()
        await env.mgr.stop("demo", "A-06.1")
        await env.until(lambda: any(lv.agent_id == "A-04" for lv in env.mgr.live.values()), what="A-04 live")
        await env.until(lambda: len(calls) == 2 and env.mgr._launching == 0, what="both starts tried")
        assert calls == ["A-05", "A-04"]
        assert task_row(env, t1)["status"] == "stuck" and task_row(env, t2)["status"] == "building"
        await env.mgr.stop_all()

    run(go())


def test_the_database_write_lock_is_not_held_while_the_start_fails(env, monkeypatch):
    """A second connection can write while the failing start is awaiting the adapter."""
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        wrote = []

        async def refuse(spec):
            other = env.mgr._db()
            with other as c:
                c.execute("UPDATE project SET share = share WHERE id = 'demo'")
                c.commit()
            wrote.append(True)
            raise ConnectionError("refused")

        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        assert wrote and task_row(env, tid)["status"] == "stuck"

    run(go())


# immediate (not queued) start -------------------------------------------------------------------

def test_an_immediate_start_that_raises_gives_the_task_back(env, monkeypatch):
    tid = env.task()

    async def go():
        def boom(*a, **k):
            raise RuntimeError("exploded")

        monkeypatch.setattr(env.mgr, "_seat", boom)
        with pytest.raises(RuntimeError):
            await env.mgr.start_run("demo", "A-05", tid)
        assert task_row(env, tid)["status"] == "ready"  # nothing ran, the same as a refused start

    run(go())


# positive control and edge cases ---------------------------------------------------------------

def test_a_crash_after_the_first_message_is_not_a_failed_start(env, monkeypatch):
    tid = env.task()

    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("died mid-run")
        yield  # pragma: no cover

    async def go():
        env.sdk.behavior = behavior
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] == "failed", what="failed")
        assert task_row(env, tid)["status"] == "building"  # a started run keeps its task, as before

    run(go())


def test_a_start_failing_after_the_run_row_exists_still_ends_the_run(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        real = env.mgr._set_agent

        def boom(pid, agent_id, **fields):
            if agent_id == "A-05" and fields.get("status") == "starting" and fields.get("step") is None:
                raise RuntimeError("agent row write failed")  # after the run row was written
            return real(pid, agent_id, **fields)

        monkeypatch.setattr(env.mgr, "_set_agent", boom)
        await free_the_slot(env)
        r = env.run("A-05.1")
        assert r["status"] == "failed" and task_row(env, tid)["status"] == "stuck"
        assert "A-05.1" not in [k[1] for k in env.mgr.live]

    run(go())


@pytest.mark.parametrize("change, expected", [
    ("status = 'cancelled'", ("cancelled", "A-05")),  # the task moved on
    ("agent_id = 'A-04'", ("building", "A-04")),  # another agent took the task meanwhile
])
def test_a_task_that_moved_on_is_not_pulled_back_to_stuck(env, monkeypatch, change, expected):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        async def refuse(spec):
            env.conn.execute(f"UPDATE task SET {change} WHERE project_id='demo' AND id=?", (tid,))
            env.conn.commit()
            raise ConnectionError("refused")

        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        t = task_row(env, tid)
        assert (t["status"], t["agent_id"]) == expected
        assert env.run("A-05.1")["status"] == "failed"  # the failure itself is still recorded

    run(go())


def test_two_starts_for_one_task_are_refused(env):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid, "A-05")
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-04", tid)
        assert e.value.status == 409 and e.value.code == "TASK_BUSY"
        assert task_row(env, tid)["agent_id"] == "A-05"
        assert [q["agent_id"] for q in env.mgr.queued()] == ["A-05"]
        await env.mgr.stop_all()

    run(go())


# restart ----------------------------------------------------------------------------------------

def test_restart_with_a_lost_queued_start_moves_the_task_out_of_building(env):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        # the process dies here: the queue is memory only; the next start runs recover on the same DB
        env.mgr.live.clear()
        env.mgr.queue.clear()
        env.mgr.recover()

    run(go())
    t = task_row(env, tid)
    assert t["status"] == "stuck"
    assert "restart" in (status_notes(env, tid)[-1]["note"] or "")
    assert env.agent("A-05")["status"] != "starting"
    assert task_row(env, "T-2")["status"] == "building"  # the holder's run did start: resumable, left alone


def test_restart_keeps_a_building_task_whose_run_was_interrupted(env):
    """Positive control: a run that really started is resumable, so its task stays building."""
    tid = env.task()

    async def go():
        env.sdk.behavior = hang_behavior()
        await env.mgr.start_run("demo", "A-05", tid)
        env.mgr.live.clear()
        env.mgr.recover()

    run(go())
    assert task_row(env, tid)["status"] == "building"
