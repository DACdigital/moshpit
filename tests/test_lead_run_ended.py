"""A question routed to the lead whose lead run ends without answering it goes to the human, with the reason. A run
that another lead takes over from (restart, handoff) keeps the question with the lead. Real gate engine and run
manager, fake SDK."""

import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.events import EventBus
from moshpit.gates import approvals, questions
from moshpit.gates.autonomy import set_autonomy
from moshpit.lead import LeadAgent
from moshpit.runs.manager import HANDOFF_PROMPT
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import AuthStatus
from tests.conftest import init_repo
from tests.fakes import init_msg, result_msg
from tests.test_approvals import DEV, set_rules
from tests.test_lead import env, lead_agent  # noqa: F401  (env is a fixture)
from tests.test_runs import finish_behavior

REASON = "the lead run ended"
LEAD_AGENT = "A-01"


def ask(conn, bus, text="Which index should the search use?") -> str:
    role = conn.execute("SELECT role_id FROM agent WHERE project_id = 'demo' AND id = ?", (DEV,)).fetchone()[0]
    batch = questions.check_batch([{"question": text, "why": "It decides the speed.", "suggested_answer": "btree",
                                    "kind": "how"}])
    a = questions.raise_batch(conn, bus, "demo", batch, role=role, agent_id=DEV, run_id=None, task_id=None)[0]
    assert a["mode"] == "lead" and a["status"] == "open"
    return a["id"]


def row(conn, aid) -> dict:
    return approvals.get(conn, "demo", aid)


def state(conn, aid) -> tuple:
    a = row(conn, aid)
    return a["mode"], a["status"], a["payload"].get("human_reason")


WITH_LEAD = ("lead", "open", None)
WITH_HUMAN = ("human", "open", REASON)


def autonomous(conn) -> None:
    set_rules(conn, "demo", ("stuck", "human", None, None), ("question", "human", None, None), autonomy="autonomous")


def wire(env, **kw) -> LeadAgent:
    lead = lead_agent(env, **kw)
    env.mgr.lead_gone_hook = lead.escalate_run_ended
    env.mgr.lead_exit_hook = lead.on_lead_exit
    return lead


def lead_hangs(env) -> asyncio.Event:
    """The lead stays in its turn until the event is set; set it to make the run fail."""
    fail = asyncio.Event()

    async def behavior(client, text):
        yield init_msg()
        await fail.wait()
        raise RuntimeError("boom")

    env.sdk.behavior = behavior
    return fail


async def ended(env, rid):
    await env.until(lambda: env.run(rid)["status"] != "running" and not env.mgr.lead_runs("demo"))
    await env.settle()


@pytest.fixture
def asked(env):  # noqa: F811
    autonomous(env.conn)
    return ask(env.conn, env.bus)


def test_a_crashed_lead_run_gives_its_open_question_to_the_human(env, asked):  # noqa: F811
    fail = lead_hangs(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        assert state(env.conn, asked) == WITH_LEAD  # the control: nothing happens while the run lives
        fail.set()
        await ended(env, "A-01.1")

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_HUMAN
    assert row(env.conn, asked)["escalated"] == 1


@pytest.mark.parametrize("how", ["stop", "kill_all"])
def test_a_stopped_lead_run_gives_its_open_question_to_the_human(env, asked, how):  # noqa: F811
    lead_hangs(env)

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        await (env.mgr.stop("demo", "A-01.1") if how == "stop" else env.mgr.kill_all())
        await ended(env, "A-01.1")

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_HUMAN


def test_a_crash_that_a_new_lead_takes_over_keeps_the_question_with_the_lead(env, asked):  # noqa: F811
    seen = {"n": 0}

    async def behavior(client, text):
        seen["n"] += 1
        yield init_msg()
        if seen["n"] == 1:
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    env.sdk.behavior = behavior

    async def go():
        lead = wire(env, auto_start=True)
        lead.restart_base_s = 0.0
        await lead.ensure("demo")
        await env.until(lambda: seen["n"] == 2 and env.mgr.lead_runs("demo"))
        await env.settle(50)
        assert state(env.conn, asked) == WITH_LEAD
        await env.mgr.stop_all()

    asyncio.run(go())


def test_when_the_restarts_are_used_up_the_question_goes_to_the_human(env, asked):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("boom")

    env.sdk.behavior = behavior

    async def go():
        lead = wire(env, auto_start=True)
        lead.restart_base_s, lead.max_restarts = 0.0, 1
        await lead.ensure("demo")
        await env.until(lambda: state(env.conn, asked) == WITH_HUMAN)

    asyncio.run(go())
    assert len(env.q("SELECT 1 FROM run WHERE agent_id = ?", LEAD_AGENT)) == 2  # only after the last lead ended


def test_a_handoff_to_a_fresh_lead_keeps_the_question_with_the_lead(env, asked):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await env.tools["A-01.1"].handoff("watch T-1")
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        await env.mgr.request_handoff("demo", "A-01.1")
        await env.until(lambda: env.mgr.lead_runs("demo") == [("demo", "A-01.2")])
        await env.until(lambda: env.run("A-01.1")["status"] == "finished")
        await env.settle()
        assert state(env.conn, asked) == WITH_LEAD
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_handoff_with_no_fresh_lead_gives_the_question_to_the_human(env, asked):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await env.tools["A-01.1"].handoff("watch T-1")
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        env.conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND id = ?",
                         (LEAD_AGENT,))  # no fresh run can start for this agent
        env.conn.commit()
        await env.mgr.request_handoff("demo", "A-01.1")
        await ended(env, "A-01.1")

    asyncio.run(go())
    assert env.run("A-01.1")["exit_reason"] == "handoff"
    assert len(env.q("SELECT 1 FROM run WHERE agent_id = ?", LEAD_AGENT)) == 1
    assert state(env.conn, asked) == WITH_HUMAN


def test_a_lead_that_fails_to_start_gives_the_question_to_the_human(env, asked):  # noqa: F811
    async def refuse(seat):
        return AuthStatus(False, "not logged in")

    env.mgr.adapter.check = refuse
    env.mgr.auth_check = True

    async def go():
        await wire(env).ensure("demo")

    asyncio.run(go())
    assert env.run("A-01.1")["status"] == "failed"
    assert state(env.conn, asked) == WITH_HUMAN


def test_a_server_shutdown_leaves_the_question_and_the_next_start_gives_it_to_the_human(env, asked):  # noqa: F811
    lead_hangs(env)

    async def go():
        lead = wire(env)
        await lead.ensure("demo")
        await env.settle()
        await env.mgr.stop_all()
        await ended(env, "A-01.1")
        assert state(env.conn, asked) == WITH_LEAD  # nobody is there to see an event while the server stops
        fresh = LeadAgent(lambda: env.mgr, env.db_path, EventBus())
        await fresh.start()
        await fresh.stop()

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_HUMAN


def dead_lead_run(conn, ended_at=None) -> None:
    """A lead run row with no process behind it: running, or ended at `ended_at`."""
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                 " VALUES ('demo', 'A-01.9', 'u-dead', ?, 'build', ?, ?, ?, ?)",
                 (LEAD_AGENT, "interrupted" if ended_at else "running", db.now(), ended_at, db.now()))
    conn.commit()


def start_up(env) -> None:
    async def go():
        lead = LeadAgent(lambda: env.mgr, env.db_path, env.bus)
        await lead.start()
        await lead.stop()

    asyncio.run(go())


def test_an_unreadable_end_time_does_not_stop_the_scan_of_overdue_questions(env, asked):  # noqa: F811
    dead_lead_run(env.conn, ended_at="not a time")

    async def go():
        lead = LeadAgent(lambda: env.mgr, env.db_path, env.bus, clock=lambda: 10**11)
        await lead.start()
        await lead.stop()

    asyncio.run(go())
    assert row(env.conn, asked)["payload"]["human_reason"].startswith("the lead did not answer in")


def test_after_a_restart_interrupted_the_lead_its_question_goes_to_the_human(env, asked):  # noqa: F811
    dead_lead_run(env.conn)
    env.mgr.recover()
    start_up(env)
    assert state(env.conn, asked) == WITH_HUMAN


def test_a_question_the_lead_got_after_its_last_run_ended_stays_with_the_lead(env):  # noqa: F811
    autonomous(env.conn)
    dead_lead_run(env.conn, ended_at="2024-01-01T12:00:00+00:00")
    asked = ask(env.conn, env.bus)
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                     " VALUES ('demo', ?, 'u-dev', ?, 'build', 'finished', ?, '2999-01-01T00:00:00+00:00', ?)",
                     (f"{DEV}.9", DEV, db.now(), db.now()))  # another role's later end does not count
    env.conn.commit()
    start_up(env)
    assert state(env.conn, asked) == WITH_LEAD  # no run held it: the timeout covers it


def test_stopping_a_lead_run_with_no_process_reaches_the_human_through_the_app(tmp_path, repo):
    app = create_app(tmp_path / "db" / "app.db")
    conn = db.connect(app.state.db_path)
    try:
        write_template(repo, "Demo", "demo")
        sync_project(conn, repo)
        autonomous(conn)
        asked = ask(conn, app.state.bus)
        dead_lead_run(conn)
        r = TestClient(app).post("/v1/projects/demo/runs/A-01.9/stop")
        assert r.status_code < 300, r.text
        assert state(conn, asked) == WITH_HUMAN
    finally:
        conn.close()


def test_a_question_answered_while_the_others_are_escalated_stays_answered(env, asked):  # noqa: F811
    second = ask(env.conn, env.bus, "Which cache should the search use?")
    dead_lead_run(env.conn, ended_at=db.now())

    class AnswersSecond(EventBus):
        def publish(self, event):
            if event.get("event") == "escalated" and event.get("approval_id") == asked:
                approvals.decide(env.conn, self, "demo", second, "answer", decider_kind="human", decider_id="human",
                                 answer="redis")
            super().publish(event)

    LeadAgent(lambda: env.mgr, env.db_path, AnswersSecond()).escalate_run_ended("demo")
    a = row(env.conn, second)
    assert (a["status"], a["escalated"]) == ("answered", 0) and not a["payload"].get("human_reason")


def test_the_timeout_does_not_escalate_a_question_the_run_end_already_did(env, asked):  # noqa: F811
    dead_lead_run(env.conn, ended_at=db.now())
    lead = LeadAgent(lambda: env.mgr, env.db_path, env.bus, clock=lambda: 10**11)  # long past every timeout
    assert lead.escalate_run_ended("demo") == [asked]
    assert lead.escalate_unanswered() == [] and lead.escalate_run_ended("demo") == []
    assert state(env.conn, asked) == WITH_HUMAN
    assert len(env.q("SELECT 1 FROM audit_event WHERE action = 'escalated approval'")) == 1


def test_two_triggers_at_the_same_moment_escalate_each_question_once(env, asked):  # noqa: F811
    dead_lead_run(env.conn, ended_at=db.now())
    seen = []

    class SecondTrigger(EventBus):
        def publish(self, event):
            if event.get("event") == "escalated":
                seen.append(event["approval_id"])
                lead.escalate_run_ended("demo")  # both other triggers fire while the first is still at work
                lead.escalate_unanswered()
            super().publish(event)

    lead = LeadAgent(lambda: env.mgr, env.db_path, SecondTrigger(), clock=lambda: 10**11)
    second = ask(env.conn, env.bus, "Which cache should the search use?")
    env.conn.execute("UPDATE run SET ended_at = ?", (db.now(),))
    env.conn.commit()
    lead.escalate_run_ended("demo")
    assert sorted(seen) == sorted([asked, second])
    assert len(env.q("SELECT 1 FROM audit_event WHERE action = 'escalated approval'")) == 2


@pytest.mark.parametrize("how", ["stop", "kill_all"])
def test_a_human_stop_starts_no_new_lead_for_a_message_still_waiting(env, how):  # noqa: F811
    autonomous(env.conn)
    lead_hangs(env)

    async def go():
        lead = wire(env, auto_start=True)
        await lead.ensure("demo")
        await env.settle()
        env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}  # a rate limit: nothing can be sent
        aid = ask(env.conn, env.bus)
        await lead.on_lead_approval("demo", aid)  # the message about the question waits to be sent
        await env.settle()
        await (env.mgr.stop("demo", "A-01.1") if how == "stop" else env.mgr.kill_all())
        await ended(env, "A-01.1")
        await asyncio.sleep(0.1)  # several polls of the waiting sender
        await env.settle()
        assert not env.mgr.lead_runs("demo") and not env.mgr.queued("demo")
        assert state(env.conn, aid) == WITH_HUMAN
        await lead.stop()

    asyncio.run(go())
    assert len(env.q("SELECT 1 FROM run WHERE agent_id = ?", LEAD_AGENT)) == 1


# only a lead run's end, only its project, only when no lead is left ---------------------------

def test_a_project_that_never_had_a_lead_run_keeps_its_question_with_the_lead(env, asked):  # noqa: F811
    assert LeadAgent(lambda: env.mgr, env.db_path, env.bus).escalate_run_ended("demo") == []
    assert state(env.conn, asked) == WITH_LEAD


def test_the_end_of_a_lead_run_does_not_touch_another_project(env, asked, tmp_path):  # noqa: F811
    other = init_repo(tmp_path / "repo2")
    write_template(other, "Demo2", "demo2")
    sync_project(env.conn, other)
    dead_lead_run(env.conn, ended_at=db.now())
    assert LeadAgent(lambda: env.mgr, env.db_path, env.bus).escalate_run_ended("demo2") == []
    assert state(env.conn, asked) == WITH_LEAD


@pytest.mark.parametrize("starts", [True, False], ids=["it finishes", "its start fails"])
def test_the_end_of_a_run_that_is_not_the_lead_s_escalates_nothing(env, asked, starts):  # noqa: F811
    async def refuse(seat):
        return AuthStatus(False, "not logged in")

    dead_lead_run(env.conn, ended_at=db.now())  # the control: a lead end would take the question
    env.sdk.behavior = finish_behavior()
    if not starts:
        env.mgr.adapter.check, env.mgr.auth_check = refuse, True
    tid = env.task()

    async def go():
        wire(env)
        await env.mgr.start_run("demo", DEV, tid)
        await env.until(lambda: env.run(f"{DEV}.1")["status"] != "running" and not env.mgr.live)
        await env.settle()

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_LEAD


def test_a_fresh_lead_that_waits_in_the_queue_keeps_the_question(env, asked):  # noqa: F811
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await env.tools["A-01.1"].handoff("watch T-1")
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}  # the fresh run must wait
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await wire(env).ensure("demo")
        await env.settle()
        await env.mgr.request_handoff("demo", "A-01.1")
        await ended(env, "A-01.1")
        assert env.mgr.queued("demo")

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_LEAD


def test_a_hook_that_fails_does_not_fail_the_stop(env):  # noqa: F811
    def broken(project_id, **how):
        raise OSError("disk")

    env.mgr.lead_gone_hook = broken
    dead_lead_run(env.conn)

    asyncio.run(env.mgr.stop("demo", "A-01.9"))
    assert env.run("A-01.9")["status"] == "interrupted"


# a queued lead that Kill the amps drops -------------------------------------------------------

def hand_off_to_a_lead_that_waits(env):
    """The lead hands off while the seat is paused: the fresh run waits in the queue."""
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await env.tools["A-01.1"].handoff("watch T-1")
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
        yield result_msg()

    env.sdk.behavior = behavior


@pytest.mark.parametrize("case", ["asked before the handoff", "asked while the fresh lead waits",
                                  "the first lead never started"])
def test_dropping_a_queued_lead_gives_every_question_it_holds_to_the_human(env, case):  # noqa: F811
    autonomous(env.conn)
    hand_off_to_a_lead_that_waits(env)
    held = []

    async def go():
        lead = wire(env, auto_start=True)
        if case == "the first lead never started":
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
            await lead.ensure("demo")
        else:
            if case == "asked before the handoff":
                held.append(ask(env.conn, env.bus))
            await lead.ensure("demo")
            await env.settle()
            await env.mgr.request_handoff("demo", "A-01.1")
            await ended(env, "A-01.1")
        if case != "asked before the handoff":
            held.append(ask(env.conn, env.bus))
            env.conn.execute("UPDATE approval SET lead_at = '2999-01-01T00:00:00+00:00'")  # after any run ended
            env.conn.commit()
        assert env.mgr.queued("demo") and state(env.conn, held[0]) == WITH_LEAD
        await env.mgr.kill_all()
        await env.settle()
        assert not env.mgr.queued("demo") and not env.mgr.lead_runs("demo")

    asyncio.run(go())
    assert state(env.conn, held[0]) == WITH_HUMAN


def test_dropping_a_queued_run_that_is_not_the_lead_s_escalates_nothing(env, asked):  # noqa: F811
    env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
    tid = env.task()

    async def go():
        wire(env)
        await env.mgr.start_run("demo", DEV, tid)
        assert env.mgr.queued("demo")
        await env.mgr.kill_all()

    asyncio.run(go())
    assert state(env.conn, asked) == WITH_LEAD


@pytest.mark.parametrize("restarts", [True, False], ids=["restarts used up", "no restart at all"])
def test_a_lead_that_ends_without_a_stop_keeps_the_message_about_another_approval(env, restarts):  # noqa: F811
    """Only a stop drops the waiting messages: after a crash the merge gate still brings a lead up."""
    autonomous(env.conn)
    fail = lead_hangs(env)

    async def go():
        lead = wire(env, auto_start=True)
        lead.max_restarts = 0
        if not restarts:
            env.mgr.lead_exit_hook = None
        await lead.ensure("demo")
        await env.settle()
        env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
        a = approvals.raise_gate(env.conn, env.bus, "demo", "risky", "Allow Bash(npm publish)", agent_id=DEV,
                                 role="backend-dev", action="Bash(npm publish)").approval
        assert a["mode"] == "lead"
        await lead.on_lead_approval("demo", a["id"])
        fail.set()
        await env.until(lambda: env.mgr.queued("demo"))
        await lead.stop()

    asyncio.run(go())


def test_one_project_s_unreadable_end_time_does_not_stop_the_others(env, asked, tmp_path):  # noqa: F811
    other = init_repo(tmp_path / "repo2")
    write_template(other, "Demo2", "demo2")
    sync_project(env.conn, other)
    set_autonomy(env.conn, env.bus, "demo2", "autonomous", actor_id="t")
    batch = questions.check_batch([{"question": "Which cache?", "why": "w", "suggested_answer": "a", "kind": "how"}])
    second = questions.raise_batch(env.conn, env.bus, "demo2", batch, role="backend-dev", agent_id=DEV, run_id=None,
                                   task_id=None)[0]
    assert second["mode"] == "lead"
    dead_lead_run(env.conn, ended_at="not a time")
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                     " VALUES ('demo2', 'A-01.9', 'u-2', ?, 'build', 'interrupted', ?, ?, ?)",
                     (LEAD_AGENT, db.now(), db.now(), db.now()))
    env.conn.commit()
    assert LeadAgent(lambda: env.mgr, env.db_path, env.bus).escalate_run_ended() == [second["id"]]
    assert state(env.conn, asked) == WITH_LEAD


# what the hook is told about a human's stop -----------------------------------------------------

@pytest.mark.parametrize("path", ["a queued lead is dropped", "a run with no process is stopped"])
def test_a_human_stop_tells_the_hook_it_was_a_stop(env, path):  # noqa: F811
    told = []
    env.mgr.lead_gone_hook = lambda project_id, **how: told.append(how["stopped"])

    async def go():
        if path == "a queued lead is dropped":
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
            await LeadAgent(lambda: env.mgr, env.db_path, env.bus).ensure("demo")
            await env.mgr.kill_all()
        else:
            dead_lead_run(env.conn)
            await env.mgr.stop("demo", "A-01.9")

    asyncio.run(go())
    assert told == [True]  # so the messages still waiting for that lead are dropped


# a lead that was still queued when the server went down -----------------------------------------

@pytest.mark.parametrize("ran_before", [True, False], ids=["a fresh lead after a handoff", "the first lead"])
def test_a_restart_that_loses_a_queued_lead_gives_its_questions_to_the_human(env, ran_before):  # noqa: F811
    autonomous(env.conn)
    hand_off_to_a_lead_that_waits(env)
    held = []

    async def go():
        lead = wire(env)
        if ran_before:
            await lead.ensure("demo")
            await env.settle()
            await env.mgr.request_handoff("demo", "A-01.1")
            await ended(env, "A-01.1")
        else:
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 9999}
            await lead.ensure("demo")
        held.append(ask(env.conn, env.bus))
        env.conn.execute("UPDATE approval SET lead_at = '2999-01-01T00:00:00+00:00'")  # after any run ended
        env.conn.commit()
        assert env.mgr.queued("demo") and state(env.conn, held[0]) == WITH_LEAD
        env.mgr.queue.clear()  # the process dies: the queue lives only in memory
        env.mgr.recover()

    asyncio.run(go())
    assert state(env.conn, held[0]) == WITH_HUMAN


def test_a_restart_that_loses_a_queued_run_of_another_role_escalates_nothing(env, asked):  # noqa: F811
    env.conn.execute("UPDATE agent SET status = 'starting', step = 'queued' WHERE project_id = 'demo' AND id = ?",
                     (DEV,))
    env.conn.commit()
    wire(env)
    env.mgr.recover()
    assert state(env.conn, asked) == WITH_LEAD


def test_a_run_end_scan_that_fails_at_start_does_not_cost_the_overdue_scan(env, asked):  # noqa: F811
    class Broken(LeadAgent):
        def escalate_run_ended(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

    async def go():
        lead = Broken(lambda: env.mgr, env.db_path, env.bus, clock=lambda: 10**11)
        await lead.start()
        await lead.stop()

    asyncio.run(go())
    assert row(env.conn, asked)["payload"]["human_reason"].startswith("the lead did not answer in")


def test_a_new_app_on_the_same_database_gives_a_lost_queued_lead_s_question_to_the_human(tmp_path, repo):
    path = tmp_path / "db" / "app.db"
    create_app(path)
    conn = db.connect(path)
    try:
        write_template(repo, "Demo", "demo")
        sync_project(conn, repo)
        autonomous(conn)
        asked = ask(conn, EventBus())
        conn.execute("UPDATE agent SET status = 'starting', step = 'queued' WHERE project_id = 'demo' AND id = ?",
                     (LEAD_AGENT,))
        conn.commit()
        create_app(path)  # the restart: recovery runs while the app is built
        assert state(conn, asked) == WITH_HUMAN
    finally:
        conn.close()


def test_a_restart_with_no_lead_in_the_queue_leaves_the_question_with_the_lead(env, asked):  # noqa: F811
    wire(env)
    env.mgr.recover()
    assert state(env.conn, asked) == WITH_LEAD
