"""The planning step of the autonomous flow: moshpit starts the planner itself once Build has no plan, and stops
trying after three failed tries."""

import asyncio
import threading

import pytest

from moshpit import stops
from moshpit.flow import autopilot
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.workers.base import AuthStatus
from tests.fakes import result_msg
from tests.flow_env import PLAN
from tests.test_autopilot_advance import advance, auto, flow, rows, told  # noqa: F401
from tests.test_autopilot_turns import status, tries
from tests.waiting import hold_open, until


@pytest.fixture
def build(flow, monkeypatch):
    async def nobody_calls():  # only the test takes a step
        pass

    flow.c.app.state.flow.go_on = nobody_calls
    flow.approve_design()
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    flow.ok(flow.c.put(f"{flow.p}/autonomy", json={"autonomy": "autonomous"}))
    return flow


def planners(f):
    return len(f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                     " WHERE r.project_id = 'demo' AND a.role_id = 'planner'"))


def over(f):
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "planner", or_idle=True), "planner run over")


def gave_up(f):
    return [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")]


def writes_plan(f):
    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner


def busy_planner(f):
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["planner"] = held
    return release


def card(f):
    return f.get("/next").json()["action"]


def start(f, n=1):
    """A step that has to start the planner. It fails at once when none starts, so no later wait runs out for it."""
    advance(f)
    assert planners(f) == n, "moshpit started no planner"


def started(f):
    """The same for moshpit's own callers, which start it in the background."""
    until(lambda: planners(f), "moshpit started no planner", wait_s=10)


def three_then_give_up(f):
    for n in range(1, 4):
        start(f, n)
        f.until(lambda: len(tries(f)) == n, f"try {n}")
        over(f)
    advance(f)
    advance(f)
    assert planners(f) == 3
    assert gave_up(f) == [("planning", 3)]


def test_it_starts_the_planner_once(build):
    f = build
    second_planner(f)
    release = busy_planner(f)
    advance(f)
    advance(f)
    assert planners(f) == 1
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'started planning'") == []  # not a person's start
    release.set()


def second_planner(f):
    """With two planner agents a second start would be taken: only the flow itself holds it back."""
    with f.c.app.state.flow.conn() as c:
        row = dict(c.execute("SELECT * FROM agent WHERE project_id = 'demo' AND role_id = 'planner'").fetchone())
        row.update(id="A-99", stage_name="Second planner", **({"uid": "second-planner"} if "uid" in row else {}))
        c.execute(f"INSERT INTO agent ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        c.commit()


def test_a_waiting_planner_counts_as_one_that_runs(build):
    f = build
    second_planner(f)
    release = busy_planner(f)
    advance(f)
    run = f.c.app.state.flow.live_run("demo", "planner")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)  # a person cut the turn: the run is theirs, and it is no try
    release.set()
    f.until(lambda: status(f, "planner") == "waiting", "idle")
    advance(f)
    assert planners(f) == 1 and tries(f) == []


def test_a_planner_waiting_for_a_slot_is_not_started_again(build):
    f = build
    mgr = f.c.app.state.runs
    mgr.global_cap = 0
    advance(f)
    advance(f)
    assert len([e for e in mgr.queue if e.project_id == "demo"]) == 1


def test_no_give_up_while_a_planner_is_still_queued(build):
    f = build
    mgr = f.c.app.state.runs
    mgr.global_cap = 0
    advance(f)
    assert mgr.queue, "moshpit started no planner"
    with f.c.app.state.flow.conn() as c:  # the last try is stored while a planner is still there
        for i in range(3):
            autopilot.try_failed(c, "demo", "planning", f"A-02.{90 + i}", "the run failed")
        c.commit()
    advance(f)
    assert gave_up(f) == [] and told(f) == []


def test_a_person_pressing_start_at_the_same_moment_gets_one_planner(build):
    f = build
    release = busy_planner(f)
    state = f.c.app.state.flow

    async def both():
        return await asyncio.gather(autopilot.advance(state, "demo"), asyncio.to_thread(f.post, "/planning/start"))

    f.c.portal.call(both)
    assert planners(f) == 1
    release.set()


def test_a_written_plan_ends_the_step(build):
    f = build
    writes_plan(f)
    start(f)
    f.until(lambda: f.approvals("spec"), "spec gate")
    over(f)
    advance(f)
    assert planners(f) == 1 and tries(f) == []


def test_tasks_that_were_all_cancelled_are_not_planned_again(build):
    f = build
    writes_plan(f)
    start(f)
    f.until(lambda: f.approvals("spec"), "spec gate")
    over(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'cancelled' WHERE project_id = 'demo'")
        c.commit()
    advance(f)
    assert planners(f) == 1


def test_a_roadmap_without_a_task_is_no_plan(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO milestone (project_id, id, name, position) VALUES ('demo', 'M1', 'Core', 1)")
        c.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                  " VALUES ('demo', 'R-1', 'M1', 'Add', 1, 's.md')")
        c.commit()
    release = busy_planner(f)
    advance(f)
    assert planners(f) == 1
    release.set()


def test_the_card_shows_a_give_up_over_a_roadmap_without_a_task(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO milestone (project_id, id, name, position) VALUES ('demo', 'M1', 'Core', 1)")
        c.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                  " VALUES ('demo', 'R-1', 'M1', 'Add', 1, 's.md')")
        for i in range(3):
            autopilot.try_failed(c, "demo", "planning", f"A-02.{90 + i}", "the run failed")
        c.commit()
    advance(f)
    assert card(f)["title"] == "moshpit stopped trying"


def test_a_planner_that_crashes_after_it_wrote_the_plan_is_no_try(build):
    f = build

    async def writes_then_crashes(client, text, tools):
        await tools.plan_write(PLAN)
        raise RuntimeError("the worker fell over")

    f.script.on["planner"] = writes_then_crashes
    start(f)
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE project_id = 'demo' AND status = 'failed'"), "crashed")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert tries(f) == []


@pytest.mark.parametrize("ends", ["no plan", "refused plan", "error", "done", "crash"])
def test_a_planner_that_leaves_no_plan_is_tried_three_times(build, ends):
    f = build
    if ends == "refused plan":
        async def refused(client, text, tools):
            with pytest.raises(Exception, match="BAD_PLAN|items"):
                await tools.plan_write({"milestones": []})
        f.script.on["planner"] = refused
    elif ends == "error":
        script = f.sdk.behavior

        async def fails(client, text):
            async for m in script(client, text):
                if type(m).__name__ != "ResultMessage":
                    yield m
            yield result_msg(subtype="error_during_execution", is_error=True)

        f.sdk.behavior = fails
    elif ends == "done":
        async def done(client, text, tools):
            await tools.done("nothing", [])
        f.script.on["planner"] = done
    elif ends == "crash":
        async def crashes(client, text, tools):
            raise RuntimeError("the worker fell over")
        f.script.on["planner"] = crashes
    three_then_give_up(f)
    assert told(f) and "planning" in told(f)[0]
    a = card(f)
    assert a["title"] == "moshpit stopped trying" and a["detail"]
    assert f.sql("SELECT 1 FROM stop_work") == []  # not a person's stop


def test_after_three_tries_the_card_starts_planning_for_a_person(build):
    f = build

    async def no_plan(client, text, tools):
        pass
    f.script.on["planner"] = no_plan
    three_then_give_up(f)
    assert card(f)["replan"] is True
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: planners(f) == 4, "the planner of the person")
    over(f)
    assert "replan" not in card(f)


def test_a_start_that_fails_from_the_queue_is_tried_three_times(build):
    f = build
    mgr = f.c.app.state.runs

    async def refused(seat):
        return AuthStatus(False, None, "not logged in")

    mgr.auth_check, mgr.adapter.check = True, refused
    for n in range(1, 4):
        mgr.global_cap = 0
        advance(f)
        assert mgr.queue, "moshpit started no planner"
        assert len(tries(f)) == n - 1
        mgr.global_cap = None
        f.c.portal.call(mgr.wake_queue)
        f.until(lambda: len(tries(f)) == n, f"try {n}")
    advance(f)
    assert gave_up(f) == [("planning", 3)]


def test_a_turn_with_an_open_question_is_no_try(build):
    f = build

    async def asks(client, text, tools):
        await tools.ask("Which database?", ["SQLite", "Postgres"], None, "outward", why="The database decides the schema.",
                        option_effects=["SQLite: one file, no server.", "Postgres: a server to run and keep up."])

    f.script.on["planner"] = asks
    start(f)
    f.until(lambda: f.approvals("stuck"), "question")
    f.c.portal.call(asyncio.sleep, 0.2)
    advance(f)
    assert planners(f) == 1 and tries(f) == []


def test_a_persons_start_clears_the_give_up(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        for i in range(3):
            autopilot.try_failed(c, "demo", "planning", f"A-02.{90 + i}", "the run failed")
        c.commit()
    advance(f)
    assert gave_up(f) == [("planning", 3)] and planners(f) == 0
    release = busy_planner(f)
    f.ok(f.post("/planning/start"), 201)
    with f.c.app.state.flow.conn() as c:
        assert not autopilot.gave_up(c, "demo", "planning") and autopilot.tries(c, "demo", "planning") == 0
    release.set()


@pytest.mark.parametrize("hold", ["kill", "pause", "stopped planner", "reopened"])
def test_a_hold_keeps_moshpit_from_planning(build, hold):
    f = build
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'planner'")[0]["id"]
    with f.c.app.state.flow.conn() as c:
        if hold == "kill":
            stops.stop(c, "demo", stops.PROJECT)
        elif hold == "pause":
            c.execute("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('demo', '2026-01-01')"
                      " ON CONFLICT(project_id) DO UPDATE SET paused_at = excluded.paused_at")
        elif hold == "stopped planner":
            stops.stop_work(c, "demo", agent)
        else:
            c.execute("UPDATE phase SET status = 'reopened' WHERE project_id = 'demo' AND id = 'build'")
        c.commit()
        assert autopilot.held(c, "demo", "planning")
    advance(f)
    assert planners(f) == 0 and tries(f) == [] and gave_up(f) == []


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_nothing_changes(build, monkeypatch, off):
    f = build
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    advance(f)
    assert planners(f) == 0
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: status(f, "planner") == "waiting", "turn over")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert status(f, "planner") == "waiting" and tries(f) == []


def test_a_project_without_a_design_phase_is_planned(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        c.execute("DELETE FROM phase WHERE project_id = 'demo' AND id = 'design'")
        c.commit()
    release = busy_planner(f)
    advance(f)
    assert planners(f) == 1
    release.set()


def test_a_start_that_is_refused_for_good_gives_up_at_once(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'planner'")
        c.commit()
    advance(f)
    advance(f)
    assert gave_up(f) == [("planning", 0)]


def test_outside_build_there_is_nothing_to_plan(auto):
    f = auto  # the project is in Design, and three planner runs failed before Build was reversed
    with f.c.app.state.flow.conn() as c:
        for i in range(3):
            autopilot.try_failed(c, "demo", "planning", f"A-02.{90 + i}", "the run failed")
        c.commit()
    advance(f)
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer"), "the design step")
    assert planners(f) == 0 and gave_up(f) == []


def test_a_planner_turn_that_ends_after_build_was_left_is_no_try(build):
    f = build
    release = busy_planner(f)
    start(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
        c.commit()
    release.set()
    f.until(lambda: status(f, "planner") == "waiting", "turn over")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert tries(f) == []


def test_nothing_is_planned_while_the_server_stops(build):
    f = build
    mgr = f.c.app.state.runs
    mgr._closing = True
    advance(f)
    mgr._closing = False
    assert planners(f) == 0


def test_a_refusal_that_only_means_wait_is_no_give_up(build, monkeypatch):
    f = build

    async def busy(pid, note=None):
        raise GateError(409, "AGENT_BUSY", "all agents with role 'planner' are busy")

    monkeypatch.setattr(f.c.app.state.flow, "start_planning", busy)
    advance(f)
    assert gave_up(f) == [] and tries(f) == []


def no_new_plan(f):
    return f.sql("SELECT 1 FROM audit_event WHERE action = 'planner ended without a new plan'")


def test_a_replan_turn_that_writes_nothing_ends_the_run_and_is_no_try(build):
    f = build
    writes_plan(f)
    start(f)
    f.until(lambda: f.approvals("spec"), "spec gate")
    over(f)
    assert no_new_plan(f) == []
    f.script.on.pop("planner")  # it answers in words only
    f.ok(f.post("/planning/start"), 201)
    over(f)
    assert tries(f) == [] and len(no_new_plan(f)) == 1


def test_a_planner_that_is_done_after_it_wrote_the_plan_ran_with_a_plan(build):
    f = build

    async def writes_and_is_done(client, text, tools):
        await tools.plan_write(PLAN)
        await tools.done("planned", [])

    f.script.on["planner"] = writes_and_is_done
    start(f)
    over(f)
    assert no_new_plan(f) == [] and tries(f) == []


@pytest.mark.parametrize("first", ["moshpit", "a person"])
def test_with_two_planner_agents_there_is_still_one_planner(build, first):
    f = build
    second_planner(f)
    release = busy_planner(f)
    if first == "moshpit":
        advance(f)
    else:
        f.ok(f.post("/planning/start"), 201)
    assert f.post("/planning/start").status_code == 409
    assert planners(f) == 1
    release.set()


@pytest.mark.parametrize("how", ["ask", "ask_po"])
def test_a_planner_done_with_its_question_open_is_a_try_and_waits_for_the_answer(build, how):
    f = build
    f.c.app.state.runs.ask_wait_s = 0.01

    async def asks_and_is_done(client, text, tools):
        if how == "ask":
            await tools.ask("Which database?", ["SQLite", "Postgres"], None, "outward", why="The database decides the schema.",
                            option_effects=["SQLite: one file, no server.", "Postgres: a server to run and keep up."])
        else:
            await tools.ask_po("Which database?", "c", ["SQLite", "Postgres"], "SQLite", True, "outward",
                               why="The database decides the schema.",
                               option_effects=["SQLite: one file, no server.", "Postgres: a server to run and keep up."])
        await tools.done("asked", [])

    f.script.on["planner"] = asks_and_is_done
    start(f)
    f.until(lambda: len(tries(f)) == 1, "one try")
    over(f)
    advance(f)
    assert planners(f) == 1
    assert tries(f) == ["the planner's turn ended with its question still open"]
    assert gave_up(f) == []


@pytest.mark.parametrize("who,title", [("lead", "The lead is deciding"), ("human", "moshpit waits for you")])
def test_the_card_says_who_has_to_answer_the_planner(build, who, title):
    f = build
    with f.c.app.state.flow.conn() as c:
        agent = c.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'planner'").fetchone()["id"]
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "stuck", "Which database?", agent_id=agent,
                             payload={"questions": [{"question": "Which database?"}]})
        c.execute("UPDATE approval SET mode = ? WHERE project_id = 'demo' AND gate = 'stuck'", (who,))
        c.commit()
    advance(f)
    assert planners(f) == 0
    if who == "lead":
        assert card(f)["title"] == title


def test_the_card_does_not_say_moshpit_goes_on_while_a_stop_holds_planning(build):
    f = build
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'planner'")[0]["id"]
    assert card(f)["title"] == "moshpit goes on"
    with f.c.app.state.flow.conn() as c:
        stops.stop_work(c, "demo", agent)
        c.commit()
    assert card(f)["title"] == "moshpit waits for you"


def test_a_planner_turn_a_person_cut_stays_theirs(build):
    f = build
    release = busy_planner(f)
    advance(f)
    mgr = f.c.app.state.runs
    run = f.c.app.state.flow.live_run("demo", "planner")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    release.set()
    f.until(lambda: status(f, "planner") == "waiting", "idle")

    async def end():
        await mgr.stop("demo", run, by_moshpit=True)  # the run ends, and no person stopped the planner

    f.c.portal.call(end)
    over(f)
    advance(f)
    assert planners(f) == 1 and tries(f) == []
    assert card(f)["title"] == "moshpit waits for you" and "cut" in card(f)["detail"]


def test_the_planner_starts_and_is_given_up_with_no_call_from_the_test(build):
    f = build
    del f.c.app.state.flow.go_on  # the real callers

    async def crashes(client, text, tools):
        raise RuntimeError("the worker fell over")

    f.script.on["planner"] = crashes
    f.c.portal.call(f.c.app.state.flow.go_on)
    started(f)
    f.until(lambda: gave_up(f), "gave up")
    assert gave_up(f) == [("planning", 3)] and planners(f) == 3


def refuse_tries(f):
    """Every row of a failed try fails, as on a broken database."""
    with f.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_row BEFORE INSERT ON audit_event WHEN NEW.action = 'autopilot try failed'"
                  " BEGIN SELECT RAISE(ABORT, 'boom'); END")
        c.commit()


def mend(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("DROP TRIGGER no_row")
        c.commit()


@pytest.mark.parametrize("ends", ["crash", "no plan"])
def test_no_planner_starts_until_its_failed_try_is_stored(build, ends):
    f = build
    state = f.c.app.state.flow
    del state.go_on  # the real callers

    async def crashes(client, text, tools):
        raise RuntimeError("the worker fell over")

    if ends == "crash":
        f.script.on["planner"] = crashes
    refuse_tries(f)
    f.c.portal.call(state.go_on)
    started(f)
    f.until(lambda: card(f)["title"] == "moshpit waits for you", "the card says that nothing starts")
    f.c.portal.call(state.go_on)
    f.c.portal.call(asyncio.sleep, 0.2)
    assert planners(f) == 1 and tries(f) == [] and "cannot store a failed try" in card(f)["detail"]
    mend(f)
    f.c.portal.call(state.go_on)  # as the tick does
    f.until(lambda: gave_up(f), "gave up")
    assert gave_up(f) == [("planning", 3)] and planners(f) == len(tries(f)) == 3
    assert set(tries(f)) == {"the planner's turn ended without a plan" if ends == "no plan" else "the run crashed"}


def test_a_persons_start_forgets_a_planner_try_that_was_not_stored(build):
    f = build

    async def crashes(client, text, tools):
        raise RuntimeError("the worker fell over")

    f.script.on["planner"] = crashes
    refuse_tries(f)
    start(f)
    f.until(lambda: f.c.app.state.flow._uncounted, "a try that waits")
    over(f)
    release = busy_planner(f)
    f.ok(f.post("/planning/start"), 201)
    mend(f)
    advance(f)
    assert tries(f) == [] and planners(f) == 2
    release.set()


def test_with_a_plan_a_second_planner_agent_may_take_a_replan(build):
    f = build
    writes_plan(f)
    start(f)
    f.until(lambda: f.approvals("spec"), "spec gate")
    over(f)
    second_planner(f)
    release = busy_planner(f)
    f.ok(f.post("/planning/start"), 201)
    f.ok(f.post("/planning/start"), 201)  # as before: only a first plan has one planner
    release.set()


@pytest.mark.parametrize("what", ["full context", "decision", "answer"])
def test_only_a_person_frees_the_planner_turn_they_cut(build, what):
    """moshpit itself writes to the run after the cut, or hands it off: that is no go-ahead."""
    f = build
    mgr, state = f.c.app.state.runs, f.c.app.state.flow
    release, turns, full = threading.Event(), [], [what == "full context"]

    async def works(client, text, tools):
        turns.append(text)
        part = 90 if full[0] else 10
        client.contexts = [{"totalTokens": part * 1000, "maxTokens": 100000, "percentage": part}]
        if len(turns) == 1:
            await hold_open(release)

    f.script.on["planner"] = works
    start(f)
    f.until(lambda: turns, "the turn")
    run = state.live_run("demo", "planner")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    release.set()
    f.until(lambda: not mgr.live[("demo", run)].turn_active, "the cut turn is over")
    if what == "decision":
        f.c.portal.call(mgr.broadcast, "demo", "New decision D-1: blue.")
    elif what == "answer":
        f.c.portal.call(mgr.deliver, "demo", run, "Answer to your question: blue")
    if what != "full context":
        f.until(lambda: len(turns) == 2, "the message reached the run")
    f.until(lambda: not state.background, "nothing in the background")
    advance(f)
    assert planners(f) == 1 and tries(f) == [] and state.live_run("demo", "planner") == run
    assert "You cut the planner's turn" in card(f)["detail"]
    full[0] = False
    f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: tries(f) == ["the planner's turn ended without a plan"], "judged again after the person's message")
