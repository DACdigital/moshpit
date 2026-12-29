"""A run the database calls running while no process is behind it is shown as stale, never as working: the runs
API, the project's agents and the home card. Nothing is written; a stop ends it."""

from types import SimpleNamespace

import pytest

from moshpit import db
from moshpit.api import project_detail
from moshpit.flow import buildstart, next_action
from moshpit.runs.routes import list_runs_data
from tests.run_env import Env
from tests.test_runs import hang_behavior, run
from tests.test_stop_dead_runs import dead_run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def ghost(e, agent="A-05", rid="A-05.1", status="running"):
    e.conn.execute("UPDATE agent SET status = ? WHERE project_id = 'demo' AND id = ?", (status, agent))
    dead_run(e, "demo", rid, agent)


def shown(e, agent="A-05"):
    agents = project_detail(e.conn, "demo", e.mgr.data_dir, e.mgr)["agents"]
    return next(a["status"] for a in agents if a["id"] == agent)


def states(e):
    return {r["id"]: r["state"] for r in list_runs_data(e.mgr, "demo")["items"]}


@pytest.mark.parametrize("status", ["starting", "running", "waiting"])
def test_a_run_with_no_process_is_shown_as_stale(env, status):
    e = env
    ghost(e, status=status)
    assert states(e) == {"A-05.1": "stale"}
    assert e.mgr.get_run("demo", "A-05.1")["state"] == "stale"
    assert shown(e) == "stale"
    assert e.agent("A-05")["status"] == status and e.run("A-05.1")["status"] == "running"  # nothing is written


def test_an_agent_that_is_not_working_keeps_its_state(env):
    e = env
    ghost(e, status="paused")
    assert shown(e) == "paused"


def test_a_live_run_is_not_stale_and_its_agent_is_not_either(env):
    e = env
    e.sdk.behavior = hang_behavior()
    tid = e.task()

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.agent("A-05")["status"] == "running", what="the run is up")
        dead_run(e, "demo", "A-05.9", "A-05")  # an old dead row beside the live one
        seen = states(e), shown(e), e.mgr.stale_runs(e.conn, "demo")
        await e.mgr.stop("demo", "A-05.1")
        await e.until(lambda: not e.mgr.live, what="the run ends")
        return seen

    listed, agent, runs_held = run(go())
    assert listed == {"A-05.1": "running", "A-05.9": "stale"}
    assert agent == "running" and runs_held == {"A-05.9": "A-05"}


def test_a_finishing_run_is_not_stale(env):
    e = env
    ghost(e)
    e.mgr._finishing.add(("demo", "A-05.1"))  # it left live; its row is not written yet
    assert states(e) == {"A-05.1": "running"} and shown(e) == "running"


def test_an_agent_with_another_run_that_is_starting_is_not_stale(env):
    e = env
    ghost(e)
    e.mgr._starting[("demo", "A-05.2")] = SimpleNamespace(project_id="demo", agent_id="A-05", run_id="A-05.2")
    assert set(e.mgr.stale_runs(e.conn, "demo")) == {"A-05.1"} and e.mgr.stale_agents(e.conn, "demo") == set()
    e.mgr._starting.clear()


def test_an_agent_with_another_run_in_the_queue_is_not_stale(env):
    e = env
    e.sdk.behavior = hang_behavior()
    tid = e.task()
    e.mgr.seats[e.mgr._seat_key(e.conn, e.agent("A-05"))] = {"windows": {}, "paused_until": e.now + 9999}

    async def go():
        assert (await e.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        dead_run(e, "demo", "A-05.9", "A-05")
        seen = e.mgr.stale_agents(e.conn, "demo")
        await e.mgr.stop_all()
        return seen

    assert run(go()) == set()


def test_with_no_open_work_the_home_card_asks_to_stop_the_stale_run(env, monkeypatch):
    e = env
    monkeypatch.setattr(buildstart, "setup_text", lambda c, pid: None)  # a project whose checks can run
    e.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    e.conn.commit()
    tid = e.task()
    e.conn.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND id = ?", (tid,))
    e.conn.commit()
    assert next_action.compute(e.conn, "demo", e.mgr)["action"]["title"] == "Built: 1 of 1 task is done"
    ghost(e)
    action = next_action.compute(e.conn, "demo", e.mgr)["action"]
    assert (action["title"], action["screen"]) == ("A-05's run has no process. Stop it.", "runs")


@pytest.mark.parametrize("where", ["live", "queue", "_starting"])
def test_the_same_agent_id_in_another_project_does_not_hide_a_stale_one(env, where):
    e = env
    ghost(e)
    other = SimpleNamespace(project_id="demo2", agent_id="A-05", run_id="A-05.1")
    held = getattr(e.mgr, where)
    held.append(other) if where == "queue" else held.__setitem__(("demo2", "A-05.1"), other)
    seen = e.mgr.stale_agents(e.conn, "demo")
    held.clear()
    assert seen == {"A-05"}


def test_the_home_card_does_not_count_a_stale_agent_as_working(env):
    e = env
    e.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    e.conn.commit()
    tid = e.task()
    e.conn.execute("UPDATE task SET status = 'building', agent_id = 'A-05', created_at = ? WHERE project_id = 'demo'"
                   " AND id = ?", (db.now(), tid))
    e.conn.commit()
    idle = next_action.compute(e.conn, "demo", e.mgr)
    ghost(e)
    assert next_action.compute(e.conn, "demo", e.mgr)["action"] == idle["action"]
