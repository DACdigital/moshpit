"""The header, the home card, the crew cards and the runs list count agents the same way: an agent is running,
waiting for an answer, paused, idle or queued, as its card shows it. A run that waits for a message is idle, and so
is an agent that never ran."""

from types import SimpleNamespace

import pytest

from moshpit.api import overview_data
from moshpit.runs.routes import list_runs_data
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_runs import run
from tests.test_stop_dead_runs import dead_run

KINDS = ("running", "waiting", "paused", "idle", "queued")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.conn.execute("UPDATE agent SET started_at = '2026-01-01T00:00:00Z' WHERE project_id = 'demo'")  # all have run
    e.conn.commit()
    yield e
    e.close()


def counts(e) -> dict[str, int]:
    # overview_data reads app.state.flow.merge_on_github; Env configures no GitHub merge, so the flag is off.
    app = SimpleNamespace(state=SimpleNamespace(runs=e.mgr, flow=SimpleNamespace(merge_on_github=False)))
    project = overview_data(app, e.conn)["projects"][0]
    return {k: project[f"agents_{k}"] for k in KINDS}


def only(**kinds) -> dict[str, int]:
    return dict.fromkeys(KINDS, 0) | kinds


@pytest.mark.parametrize(("status", "step", "expected"), [
    ("running", None, only(running=1)),
    ("starting", None, only(running=1)),
    ("starting", "queued", only(queued=1)),
    ("waiting", "waiting at merge gate", only(waiting=1)),
    ("waiting", "idle", only(idle=1)),
    ("paused", "rate limit", only(paused=1)),
    ("stopped", None, only(paused=1)),
    ("stuck", "ended without done", only()),
    ("done", None, only()),
], ids=["running", "starting", "queued", "at-a-gate", "idle", "paused", "stopped", "stuck", "done"])
def test_an_agent_is_counted_as_its_card_shows_it(env, status, step, expected):
    env.conn.execute("UPDATE agent SET status = ?, step = ? WHERE project_id = 'demo' AND id = 'A-05'", (status, step))
    env.conn.commit()
    assert counts(env) == expected


def test_an_agent_that_never_ran_is_counted_as_idle(env):
    env.conn.execute("UPDATE agent SET started_at = NULL WHERE project_id = 'demo' AND id = 'A-05'")
    env.conn.commit()
    assert counts(env) == only(idle=1)


def test_a_run_that_waits_for_a_message_is_idle_in_the_count_the_list_and_the_run(env):
    e = env

    async def one_turn(client, text):
        yield init_msg()
        yield result_msg()

    e.sdk.behavior = one_turn
    tid = e.task()

    async def go():
        await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.agent("A-05")["step"] == "idle", what="the turn ends")
        listed = list_runs_data(e.mgr, "demo")["items"]
        seen = len(e.mgr.live), counts(e), [r["state"] for r in listed], e.mgr.get_run("demo", listed[0]["id"])["state"]
        await e.mgr.stop_all()
        return seen

    assert run(go()) == (1, only(idle=1), ["idle"], "idle")


def test_an_agent_whose_run_has_no_process_is_not_counted(env):
    env.conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = 'A-05'")
    dead_run(env, "demo", "A-05.1", "A-05")
    assert counts(env) == only()


def test_a_retired_agent_is_not_counted(env):
    env.conn.execute("UPDATE agent SET status = 'stopped', def_status = 'retired' WHERE project_id = 'demo' AND id = 'A-05'")
    env.conn.commit()
    assert counts(env) == only()


@pytest.mark.parametrize(("run_state", "status", "step"), [
    (None, "waiting", "idle"),  # no live run: the caller falls back to the run's row
    ("queued", "paused", "rate limit"),
    ("paused", "waiting", "idle"),
    ("waiting", "paused", "rate limit"),
])
def test_only_a_running_run_takes_the_agents_word(run_state, status, step):
    from moshpit.agent_counts import shown_state  # inside: the other tests of this file do not need the module

    agent = {"status": status, "step": step, "started_at": "2026-01-01T00:00:00Z"}
    assert shown_state(run_state, agent) == run_state


def test_a_running_run_without_an_agent_row_stays_running():
    from moshpit.agent_counts import shown_state

    assert shown_state("running", None) == "running"
