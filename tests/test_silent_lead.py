"""A lead that goes silent is stopped and started again, but not for ever: after 3 starts in 4 hours the person is
told and has to start it. A turn in which the lead did something, or a person's start, begins the count again."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from moshpit import audit, db
from moshpit.api import create_app, project_detail
from moshpit.flow import buildstart, next_action
from moshpit.lead import SILENT_GAVE_UP
from moshpit.workers import claude
from moshpit.workers.base import WorkerEvent
from tests.fakes import init_msg, result_msg, text_msg
from tests.test_lead import env  # noqa: F401  (env is a fixture)
from tests.test_lead_run_ended import wire

LEAD = "A-01"


@pytest.fixture(autouse=True)
def short_grace(monkeypatch):
    monkeypatch.setattr(claude, "STOP_GRACE_S", 0.1)  # the fake CLI never ends an interrupted turn


def silent_lead(env, answers=0):
    """Each lead run answers `answers` turns, then says nothing more."""
    left = {}

    async def behavior(client, text):
        yield init_msg()
        left.setdefault(client, answers)
        if left[client]:
            left[client] -= 1
            yield text_msg("on it")
            yield result_msg()
            return
        await asyncio.Event().wait()

    env.sdk.behavior = behavior


def runs(env):
    return [r["id"] for r in env.q("SELECT id FROM run WHERE agent_id = ? ORDER BY rowid", LEAD)]


def line(env):
    return project_detail(env.conn, "demo", env.mgr.data_dir, env.mgr)["stopped"]


async def go_silent(env):
    """35 quiet minutes: the watch stops the live lead, and its restart, if any, comes up."""
    n = len(runs(env))
    env.now += 35 * 60
    await env.mgr.end_silent()
    await env.until(lambda: env.run(runs(env)[n - 1])["status"] != "running" and not env.mgr._restarting,
                    what="the silent lead ended")
    await env.settle()


def started(env, **kw):
    lead = wire(env, auto_start=True, clock=lambda: env.now, **kw)
    lead.restart_base_s = 0.0
    return lead


def test_a_lead_that_stays_silent_is_not_restarted_for_ever(env):  # noqa: F811
    silent_lead(env)

    async def go():
        lead = started(env)
        await lead.ensure("demo")
        await env.settle()
        for _ in range(3):
            assert line(env) is None
            await go_silent(env)
        assert len(runs(env)) == 4
        await go_silent(env)
        given_up = len(runs(env)), line(env)
        await lead.ensure("demo", manual=True)
        await env.settle()
        after = line(env)
        await go_silent(env)  # a person's start: the count began again
        more = len(runs(env))
        await env.mgr.stop_all()
        return given_up, after, more

    given_up, after, more = asyncio.run(go())
    assert given_up == (4, SILENT_GAVE_UP)
    assert after is None and more == 6


def test_a_lead_that_worked_in_between_starts_the_silent_count_new(env):  # noqa: F811
    silent_lead(env, answers=1)

    async def go():
        lead = started(env)
        env.mgr.lead_worked_hook = lead.lead_worked
        await lead.ensure("demo")
        await env.settle()
        for _ in range(5):  # every run answers its first message, then hangs on the next one
            await env.mgr.send_message("demo", runs(env)[-1], "next")
            await env.settle()
            await go_silent(env)
        n = len(runs(env))
        await env.mgr.stop_all()
        return n

    assert asyncio.run(go()) == 6
    assert line(env) is None


def test_silent_ends_older_than_four_hours_do_not_count(env):  # noqa: F811
    silent_lead(env)

    async def go():
        lead = started(env)
        await lead.ensure("demo")
        await env.settle()
        for _ in range(5):
            env.now += 4 * 3600
            await go_silent(env)
        n = len(runs(env))
        await env.mgr.stop_all()
        return n

    assert asyncio.run(go()) == 6


@pytest.mark.parametrize("lead, events, stopping, reset", [
    (True, ["tool_call", "turn_end"], None, True),
    (True, ["assistant_text", "turn_end"], None, True),
    (True, ["turn_end"], None, False),
    (True, ["tool_call", "turn_end", "turn_end"], None, True),
    (True, ["tool_call", "failed_turn_end"], None, False),
    (True, ["tool_call", "turn_end"], "silent", False),
    (False, ["tool_call", "turn_end"], None, False),
], ids=["a call", "an answer", "nothing done", "once only", "a failed turn", "a stopped turn", "not the lead"])
def test_which_turns_count_as_work(env, lead, events, stopping, reset):  # noqa: F811
    told = []
    env.mgr.lead_worked_hook = told.append
    live = SimpleNamespace(project_id="demo", lead=lead, worked=False, open_calls={}, last_event=0.0,
                           exit_reason=stopping)
    for kind in events:
        data = {"is_error": True} if kind == "failed_turn_end" else {}
        env.mgr._note_activity(live, WorkerEvent("A-01.1", 1, "2026-01-01T00:00:00+00:00",
                                                 kind.removeprefix("failed_"), data))
    assert told == (["demo"] if reset else [])


def gave_up(env, reason="silent"):
    """The audit row and the lead run it names, as a give-up leaves them."""
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                     " VALUES ('demo', 'A-01.1', 'u-lead', ?, 'build', 'failed', ?, ?)", (LEAD, db.now(), db.now()))
    audit.record(env.conn, "demo", "gave up restarting lead", "run", "A-01.1", {"reason": reason})
    env.conn.commit()


@pytest.mark.parametrize("reason", ["crashed", "silent"])
def test_the_person_is_told_only_about_a_silent_give_up(env, reason):  # noqa: F811
    gave_up(env, reason)
    assert line(env) == (SILENT_GAVE_UP if reason == "silent" else None)


def test_after_the_give_up_the_home_card_says_what_is_wrong(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(buildstart, "setup_text", lambda c, pid: None)  # a project whose checks can run
    env.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    env.conn.commit()
    tid = env.task()
    env.conn.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND id = ?", (tid,))
    env.conn.commit()
    assert next_action.compute(env.conn, "demo", env.mgr)["action"]["title"].startswith("All quiet")
    gave_up(env)
    action = next_action.compute(env.conn, "demo", env.mgr)["action"]
    assert (action["title"], action["detail"]) == ("The lead stopped. Start the lead.", SILENT_GAVE_UP)


def test_the_app_connects_the_count_and_the_project_list(env):  # noqa: F811
    gave_up(env)
    app = create_app(env.db_path)
    with TestClient(app) as client:
        app.state.lead._silent_restarts["demo"] = [env.now]
        app.state.runs.lead_worked_hook("demo")
        assert "demo" not in app.state.lead._silent_restarts
        listed = client.get("/v1/overview").json()["projects"]
    assert [p["stopped"] for p in listed if p["id"] == "demo"] == [SILENT_GAVE_UP]


def test_a_silent_lead_whose_stop_ends_out_of_budget_gets_one_restart(env):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        if not env.sdk.clients.index(client):
            await client._gate.wait()  # silent until the stop interrupts it
            yield result_msg(subtype="error_max_budget_usd", is_error=True)
            return
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        lead = started(env)
        await lead.ensure("demo")
        await env.settle()
        await go_silent(env)
        await env.until(lambda: len(runs(env)) == 2 and env.run(runs(env)[1])["status"] != "starting")
        await env.settle()
        seen = runs(env), env.run(runs(env)[0])["exit_reason"], env.events(runs(env)[0], "error"), \
            env.run(runs(env)[1])["handoff_from"], len(env.sdk.clients)
        await env.mgr.stop_all()
        return seen

    ids, reason, errors, handoff_from, sessions = asyncio.run(go())
    assert (len(ids), sessions, handoff_from, reason) == (2, 2, None, "silent")
    assert [e["kind"] for e in errors if e["kind"] in ("silent", "cost_limit", "cost_gave_up")] == ["silent"]
