"""A lead that goes silent is stopped and started again, but not for ever: after 3 starts in 4 hours the person is
told and has to start it. A turn in which the lead did something, or a person's start, begins the count again."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from moshpit import audit, db
from moshpit.api import create_app, project_detail
from moshpit.flow import buildstart, next_action
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.lead import CRASHED_GAVE_UP, SILENT_GAVE_UP
from moshpit.workers import claude
from moshpit.workers.base import WorkerEvent
from tests.command_store import set_command
from tests.fakes import init_msg, result_msg, text_msg
from tests.test_lead import env  # noqa: F401  (env is a fixture)
from tests.test_lead_run_ended import ask, state, wire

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
def test_the_person_is_told_why_moshpit_gave_up_on_the_lead(env, reason):  # noqa: F811
    gave_up(env, reason)
    assert line(env) == (SILENT_GAVE_UP if reason == "silent" else CRASHED_GAVE_UP)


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


def test_after_three_restarts_of_a_crashing_lead_the_card_says_to_start_it_and_a_start_ends_that(env):  # noqa: F811
    silent_lead(env)
    env.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    env.conn.commit()
    set_command(env.conn, "test", "python3 -m pytest")  # a project whose checks can run
    tid = env.task()
    env.conn.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND id = ?", (tid,))
    env.conn.commit()

    async def go():
        lead = started(env)
        await lead.ensure("demo")
        await env.settle()
        for _ in range(4):
            last = runs(env)[-1]
            await env.mgr.stop("demo", last, by_moshpit=True)
            await env.until(lambda: not env.mgr.lead_runs("demo"), what="no lead")
            await lead.on_lead_exit("demo", last, "crashed")
            await env.settle()
        card = next_action.compute(env.conn, "demo", env.mgr)["action"]
        said = len(runs(env)), line(env), card["title"], card["detail"]
        await lead.ensure("demo", manual=True)
        await env.settle()
        after = line(env)
        await env.mgr.stop_all()
        return said, after

    said, after = asyncio.run(go())
    assert said == (4, CRASHED_GAVE_UP, "The lead stopped. Start the lead.", CRASHED_GAVE_UP) and after is None


def test_the_app_connects_the_count_and_the_project_list(env):  # noqa: F811
    gave_up(env)
    app = create_app(env.db_path)
    with TestClient(app) as client:
        app.state.lead._silent_restarts["demo"] = [env.now]
        app.state.runs.lead_worked_hook("demo")
        assert "demo" not in app.state.lead._silent_restarts
        listed = client.get("/v1/overview").json()["projects"]
    assert [p["stopped"] for p in listed if p["id"] == "demo"] == [SILENT_GAVE_UP]


async def give_up(env, lead):
    """The lead stays silent through every restart, until moshpit gives up on it."""
    silent_lead(env)
    await lead.ensure("demo")
    await env.settle()
    for _ in range(4):
        await go_silent(env)
    assert line(env) == SILENT_GAVE_UP and not env.mgr.lead_runs("demo")


RISKY = ("risky", "Allow Bash(npm publish)")


def gate(env):
    """An approval for the lead that is not a question."""
    a = approvals.raise_gate(env.conn, env.bus, "demo", *RISKY, agent_id="A-05", role="backend-dev",
                             action="Bash(npm publish)",
                             payload={"tool": "Bash", "input": {"command": "npm publish"}}).approval
    assert a["mode"] == "lead"
    return a["id"]


@pytest.mark.parametrize("way", ["new approval", "messages waiting", "server start"])
def test_nothing_starts_a_lead_after_a_silent_give_up_and_a_persons_start_takes_each_once(env, way):  # noqa: F811
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="t")

    async def go():
        lead = started(env)
        await give_up(env, lead)
        n = len(runs(env))
        question, risky = ask(env.conn, env.bus), gate(env)
        if way == "new approval":
            await lead.on_lead_approval("demo", risky)
        elif way == "messages waiting":
            lead._pending["demo"].append("one more thing")
            await lead._deliver("demo")
        else:
            await lead.wake()
        await env.settle()
        held = len(runs(env)) - n, state(env.conn, question)[:2], state(env.conn, risky)[:2]
        await lead.ensure("demo", manual=True)
        await env.settle()
        took = len(runs(env)) - n, env.sdk.clients[-1].prompts
        await env.mgr.stop_all()
        return held, took

    (new, question, risky), (more, prompts) = asyncio.run(go())
    assert (new, question, risky) == (0, ("human", "open"), ("lead", "open"))  # the question as after any give-up
    assert more == 1 and len(prompts) == 1 and prompts[0].count(RISKY[1]) == 1


def test_the_card_says_the_lead_stopped_while_an_approval_waits_for_it(env):  # noqa: F811
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="t")

    async def go():
        lead = started(env)
        await give_up(env, lead)
        gate(env)
        card = next_action.compute(env.conn, "demo", env.mgr)["action"]
        await env.mgr.stop_all()
        return card

    card = asyncio.run(go())
    assert (card["title"], card["detail"]) == ("The lead stopped. Start the lead.", SILENT_GAVE_UP)


def test_an_approval_held_by_a_silent_give_up_still_goes_to_the_person_after_the_timeout(env):  # noqa: F811
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="t")

    async def go():
        lead = started(env)
        await give_up(env, lead)
        aid = gate(env)
        await lead.on_lead_approval("demo", aid)
        lead.clock = lambda: 4_000_000_000  # long after the answer timeout
        lead.escalate_unanswered()
        await env.mgr.stop_all()
        return state(env.conn, aid)

    assert asyncio.run(go())[:2] == ("human", "open")


def test_a_lead_given_up_on_for_crashes_is_still_started_for_an_approval(env):  # noqa: F811
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="t")
    silent_lead(env)

    async def go():
        lead = started(env)
        await lead.ensure("demo")
        await env.settle()
        await env.mgr.stop("demo", runs(env)[0], by_moshpit=True)
        await env.until(lambda: not env.mgr.lead_runs("demo"), what="no lead")
        audit.record(env.conn, "demo", "gave up restarting lead", "run", runs(env)[0], {"reason": "crashed"},
                     actor_type="moshpit", actor_id="moshpit")
        env.conn.commit()
        await lead.on_lead_approval("demo", gate(env))
        await env.settle()
        n = len(runs(env))
        await env.mgr.stop_all()
        return n

    assert asyncio.run(go()) == 2
