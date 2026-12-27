"""The starter and the run queue follow the one order of the tasks."""

import asyncio

import pytest

from moshpit.runs.manager import _Entry
from tests.run_env import Env
from tests.test_acceptance import acc, to_scenario_gate, writes_tests  # noqa: F401 - acc is a fixture
from tests.test_dispatcher import ids, ready3  # noqa: F401 - ready3 is a fixture
from tests.test_queued_start_failure import queue_behind_holder


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def move_to_top(f, task, top):
    f.ok(f.post("/roadmap/order/move", json={"task": task, "before": top, "version": 0}))


def test_the_dispatcher_takes_the_task_a_person_moved_to_the_top(ready3):  # noqa: F811
    f = ready3
    t1, t2, t3 = ids(f)
    move_to_top(f, t2, t1)
    assert f.ok(f.get("/build/dispatcher"))["next"]["task_id"] == t2
    assert [x["task_id"] for x in f.ok(f.post("/build/dispatcher/pass"))["started"]] == [t2, t3]


def test_assign_all_goes_in_the_order(ready3):  # noqa: F811
    f = ready3
    t1, t2, t3 = ids(f)
    move_to_top(f, t2, t1)
    r = f.ok(f.post("/build/dispatch"))
    assert [x["task_id"] for x in r["started"]] == [t2, t3] and [x["task_id"] for x in r["waiting"]] == [t1]


def test_a_task_without_a_place_is_taken_last(ready3):  # noqa: F811
    f = ready3
    t1, t2, t3 = ids(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET place = NULL WHERE project_id = 'demo' AND id = ?", (t1,))
        c.commit()
    assert f.ok(f.get("/build/dispatcher"))["next"]["task_id"] == t2


def set_place(env, tid, place):
    env.conn.execute("UPDATE task SET place = ? WHERE project_id = 'demo' AND id = ?", (place, tid))
    env.conn.commit()


def test_a_move_reaches_a_queued_run(env):
    async def run():
        env.mgr.global_cap = 1
        older, newer = env.task("older"), env.task("newer")
        set_place(env, older, 1)
        set_place(env, newer, 2)
        await queue_behind_holder(env, older, "A-05")
        await env.mgr.start_run("demo", "A-04", newer)
        assert [e["agent_id"] for e in env.mgr.queued()] == ["A-05", "A-04"]
        set_place(env, newer, 0)  # moved to the top while both wait
        assert [e["agent_id"] for e in env.mgr.queued()] == ["A-04", "A-05"]
        await env.mgr.stop("demo", "A-06.1")  # the holder ends
        await env.until(lambda: ("demo", "A-04.1") in env.mgr.live, what="the moved task starts")
        assert [e["agent_id"] for e in env.mgr.queued()] == ["A-05"]
        await env.mgr.stop("demo", "A-04.1")
        await env.until(lambda: ("demo", "A-05.1") in env.mgr.live, what="then the other one")
        await env.mgr.stop("demo", "A-05.1")
    asyncio.run(run())


def test_places_order_only_the_tasks_of_one_project_and_never_pass_a_lead_or_a_resume(env):
    """The queue keeps its turns between projects: each project's own turns go to its tasks in their places."""
    env.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('other', 'u-other', 'other', '.', 'now')")
    for pid, tid, place in (("demo", "T-1", 2), ("demo", "T-2", 1), ("demo", "T-3", None), ("demo", "T-4", 8), ("other", "T-1", 0)):
        env.conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at, place)"
                         " VALUES (?, ?, ?, 'build', 't', 'b', 't', 't', ?)", (pid, tid, f"{pid}-{tid}", place))
    env.conn.commit()

    def entry(run, pid, tid, made, **kw):
        return _Entry(pid, "A", run, "", task_id=tid, task_created=(made, 0), **kw)

    env.mgr.queue.extend([entry("unplaced", "demo", "T-3", "0"), entry("first", "demo", "T-1", "1"), entry("between", "other", "T-1", "2"),
                          entry("second", "demo", "T-2", "3"), entry("resume", "demo", "T-1", "9", resuming=True),
                          entry("lead", "demo", "T-4", "", lead=True), entry("no task", "demo", None, "")])
    assert [e["run_id"] for e in env.mgr.queued()] == ["lead", "resume", "no task", "second", "first", "between", "unplaced"]


def test_the_test_task_takes_the_place_before_the_code_it_tests(acc):  # noqa: F811
    acc.ok(acc.decide(to_scenario_gate(acc)["id"]))
    assert {r["id"]: r["place"] for r in acc.sql("SELECT id, place FROM task")} == {"T-1": 2, "T-2": 1}
