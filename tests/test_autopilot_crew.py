"""`advance` reminds the analyst or the architect of an autonomous project, or starts it again, while it still owes
something for the Discovery gate and nobody works: at most three times per role and round. Then the give-up."""

import sqlite3
import threading

import pytest

from moshpit.flow.service import FlowService
from moshpit.flow import autopilot
from moshpit.runs.manager import RunError
from tests.flow_env import ARCH, _analyst_script, _lead_script
from tests.test_autopilot_discovery import (advance, autonomous, flow, gates, gave_up, nothing_on_its_way,  # noqa: F401
                                            question, quiet, switch_on, talk, turn_down, write)
from tests.test_autopilot_reject_limit import crew, limit  # noqa: F401
from tests.waiting import hold_open


def marked_ready(f):
    return f.sql("SELECT 1 FROM discovery WHERE architect_ready")


async def silent(client, text, tools):
    pass


async def no_step(self, pid):
    pass


@pytest.fixture(autouse=True)
def only_the_tests_steps(monkeypatch):
    """Only the test's own advance() calls: moshpit's callers (turn end, run end, tick) are tested in the callers file."""
    monkeypatch.setattr(FlowService, "_advance", no_step)


@pytest.fixture
def slow_analyst(flow, monkeypatch):
    """Autonomous, the flow on: the analyst ends its turns without a word, the architect is done."""
    flow.script.on["analyst"] = silent
    autonomous(flow)
    switch_on(monkeypatch)
    # only the test's own advance() calls: moshpit's callers (turn end, run end, tick) are tested in the callers file
    monkeypatch.setattr(FlowService, "_advance", no_step)
    flow.ok(flow.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    flow.until(lambda: marked_ready(flow), "architect ready")
    quiet(flow)
    return flow


def analyst_runs(f):
    return len(f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                     " WHERE a.role_id = 'analyst'"))


def reminded(f, role="analyst"):
    return [t for r, t in f.script.calls if r == role and autopilot.REMINDER in t]


def told(f):
    return sum(1 for r, t in f.script.calls if r == "lead" and "moshpit stopped trying" in t)


def step(f):
    advance(f)
    nothing_on_its_way(f)


def then(f, *steps):
    """Take the steps on the loop in one go: no background step runs in between."""
    async def go():
        for s in steps:
            out = s(f)
            if out is not None:
                await out
        assert f.c.app.state.flow.step_on_way("demo")  # decided, not sent
    f.c.portal.call(go)


def decide(f):
    return autopilot.advance(f.c.app.state.flow, "demo")


def tries_stored(f):
    return len(f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'"))


def test_an_idle_run_is_reminded_three_times_then_one_give_up(slow_analyst):
    f = slow_analyst
    runs = analyst_runs(f)
    for n in (1, 2, 3):
        step(f)
        assert len(reminded(f)) == n and gave_up(f) == []
    assert "not marked ready" in reminded(f)[0] and "Your brief lacks required sections" in reminded(f)[0]
    assert reminded(f, "architect") == []
    for _ in range(3):
        step(f)
    assert len(reminded(f)) == 3 and len(gave_up(f)) == 1 and "analyst" in gave_up(f)[0]
    assert analyst_runs(f) == runs == 1  # never a second run of a role
    f.until(lambda: any("not marked ready" in t for r, t in f.script.calls if r == "lead"), "lead told")


def test_a_reminder_that_works_ends_the_reminders(slow_analyst):
    f = slow_analyst
    async def answers(client, text, tools):
        await _analyst_script(client, "Discovery for project" if autopilot.REMINDER in text else text, tools)

    f.script.on["analyst"] = answers
    step(f)
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
    quiet(f)
    step(f)
    assert len(reminded(f)) == 1 and len(gates(f)) == 1 and gave_up(f) == []


@pytest.mark.parametrize("how", ["stopped run", "crash", "did not start"])
def test_a_dead_run_is_started_again(flow, monkeypatch, how):
    f = flow
    autonomous(f)
    switch_on(monkeypatch)

    async def falls(client, text, tools):
        raise RuntimeError("the worker fell over")

    f.script.on["analyst"] = falls
    if how == "stopped run":
        f.script.on["analyst"] = silent
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: marked_ready(f), "architect ready")
    quiet(f)
    f.script.on["analyst"] = _analyst_script
    if how == "stopped run":  # by moshpit: nothing is held after it
        run = f.c.app.state.flow.live_run("demo", "analyst")
        f.c.portal.call(lambda: f.c.app.state.runs.stop("demo", run, by_moshpit=True))
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "analyst"), "no run")
    advance(f)
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
    assert reminded(f) and gave_up(f) == []


def test_a_start_that_always_fails_ends_in_one_give_up(slow_analyst):
    f = slow_analyst
    flow = f.c.app.state.flow
    run = flow.live_run("demo", "analyst")
    f.c.portal.call(lambda: f.c.app.state.runs.stop("demo", run, by_moshpit=True))
    f.until(lambda: not flow.live_run("demo", "analyst"), "no run")

    async def no_start(*args, **kw):
        raise autopilot.GateError(500, "NO_WORKER", "no worker")

    flow._start = no_start
    for _ in range(5):
        step(f)
    assert len(gave_up(f)) == 1
    assert len(f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'")) == 3


def test_nobody_is_reminded_while_the_other_works(slow_analyst):
    f = slow_analyst
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["architect"] = busy
    f.ok(f.post("/discovery/messages", {"text": "One more thing.", "to": "architect"}), 202)
    f.until(lambda: f.c.app.state.runs.role_busy("demo", "architect"), "busy")
    try:
        for _ in range(4):
            advance(f)
        assert reminded(f) == [] and gave_up(f) == []
    finally:
        release.set()


def test_the_next_reminder_waits_for_the_answer_to_the_last(slow_analyst):
    f = slow_analyst
    release = threading.Event()

    async def slow(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = slow
    try:
        for _ in range(4):
            advance(f)
        f.until(lambda: reminded(f), "reminded")
        assert len(reminded(f)) == 1 and gave_up(f) == []
    finally:
        release.set()


def test_a_try_that_cannot_be_stored_sends_nothing(slow_analyst):
    f = slow_analyst
    db = f.c.app.state.db_path
    with sqlite3.connect(db) as c:
        c.execute("CREATE TRIGGER full BEFORE INSERT ON audit_event WHEN NEW.action = 'autopilot try failed'"
                  " BEGIN SELECT RAISE(ABORT, 'full'); END")
    step(f)
    assert reminded(f) == []
    with pytest.raises(sqlite3.DatabaseError):  # from now on no step at all, until the try is stored
        advance(f)
    assert reminded(f) == []
    with sqlite3.connect(db) as c:
        c.execute("DROP TRIGGER full")
    step(f)
    assert len(reminded(f)) == 1


@pytest.mark.parametrize("hold", ["paused", "analyst stopped", "cut", "question"])
def test_a_hold_means_no_reminder(slow_analyst, hold):
    f = slow_analyst
    if hold == "paused":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "a break"}))
    elif hold == "analyst stopped":
        f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'analyst')}/stop"), 202)
        nothing_on_its_way(f)
    elif hold == "cut":
        write(f, "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
                 " detail, created_at) SELECT 'cut-1', r.project_id, '2026-01-01', 'human', 'local', 'cut a turn',"
                 " 'run', r.id, '{}', '2026-01-01' FROM run r JOIN agent a ON a.project_id = r.project_id AND"
                 " a.id = r.agent_id WHERE a.role_id = 'analyst'")
    else:
        question(f, True)
    step(f)
    assert reminded(f) == [] and gave_up(f) == []


def test_a_persons_message_starts_the_count_again_and_carries_what_is_left(slow_analyst):
    f = slow_analyst
    for _ in range(4):
        step(f)
    assert len(gave_up(f)) == 1
    f.ok(f.post("/discovery/messages", {"text": "Go on."}), 202)
    nothing_on_its_way(f)
    mine = [t for r, t in f.script.calls if r == "analyst" and "Go on." in t]
    assert len(mine) == 1 and autopilot.REMINDER in mine[0]
    assert autopilot.REMINDER not in next(t for r, t in f.script.calls if r == "architect" and "Go on." in t)
    for n in (1, 2, 3):
        step(f)
        assert len(reminded(f)) == 4 + n
    step(f)
    assert len(gave_up(f)) == 2


@pytest.mark.parametrize("how", ["person", "lead", "send back"])
def test_a_new_round_starts_the_count_again(flow, monkeypatch, how):
    f = flow
    autonomous(f)
    switch_on(monkeypatch)
    talk(f)
    with f.c.app.state.flow.conn() as c:  # three reminders used in the round before
        for n in range(3):
            autopilot.try_failed(c, "demo", "discovery_analyst", f"old {n}", "reminded")
        c.commit()
    f.script.on.update({"analyst": silent, "architect": silent})
    turn_down(f, how)
    nothing_on_its_way(f)
    step(f)
    assert len(reminded(f)) == 1 and "Too wide" in reminded(f)[0] and gave_up(f) == []


def test_a_missing_estimate_is_the_architects(flow, monkeypatch):
    f = flow

    async def no_estimate(client, text, tools):
        if "Discovery for project" in text:
            for key, value in ARCH.items():
                await tools.architecture_update(key, value, True)
            await tools.discovery_ready("done")

    f.script.on.update({"architect": no_estimate, "lead": _lead_script})
    autonomous(f)
    switch_on(monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: marked_ready(f), "ready")
    quiet(f)
    step(f)
    assert "estimate" in reminded(f, "architect")[0]


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_flow_nobody_is_reminded(flow, monkeypatch, off):
    f = flow
    f.script.on["analyst"] = silent
    if off == "supervised":
        switch_on(monkeypatch)
    else:
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
        autonomous(f)
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: marked_ready(f), "architect ready")
    quiet(f)
    step(f)
    f.ok(f.post("/discovery/messages", {"text": "Go on."}), 202)
    nothing_on_its_way(f)
    assert reminded(f) == [] and f.sql("SELECT id FROM audit_event WHERE action LIKE 'started discovery%'") == []


def test_a_missing_challenge_is_asked_for(flow, monkeypatch):
    f = flow

    async def no_challenge(client, text, tools):
        if not text.startswith("Challenge round"):
            await _analyst_script(client, text, tools)

    f.script.on["analyst"] = no_challenge
    autonomous(f)
    switch_on(monkeypatch)
    talk(f, "challenge")
    step(f)
    assert "Challenge round" in reminded(f)[0] and reminded(f, "architect") == []


def test_a_fix_round_counts_anew_and_carries_the_leads_note(flow, monkeypatch):
    f = flow

    async def not_yet(client, text, tools):
        if "Discovery verdict" in text:
            await tools.verdict_write(False, "Name the users.", ["none"])

    async def quiet_after_the_note(client, text, tools):
        if "The lead says not yet" not in text and autopilot.REMINDER not in text:
            await _analyst_script(client, text, tools)

    f.script.on.update({"lead": not_yet, "analyst": quiet_after_the_note})
    autonomous(f)
    switch_on(monkeypatch)
    with f.c.app.state.flow.conn() as c:  # three reminders used before the round
        for n in range(3):
            autopilot.try_failed(c, "demo", "discovery_analyst", f"old {n}", "reminded")
        c.commit()
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'opened fix round'"), "fix round")
    nothing_on_its_way(f)
    step(f)
    assert "Name the users." in reminded(f)[-1] and gave_up(f) == []


def test_an_open_ask_of_a_role_means_no_reminder(slow_analyst):
    f = slow_analyst
    live = next(v for v in f.c.app.state.runs.live.values() if v.role_id == "analyst")
    live.asks["waits"] = None
    try:
        advance(f)
        assert f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'") == [] and gave_up(f) == []
    finally:
        live.asks.clear()


def test_after_the_last_reject_a_message_does_not_lift_the_give_up(crew):  # noqa: F811
    f = crew
    limit(f)
    quiet(f)
    f.until(lambda: told(f), "lead told")
    for n in range(3):
        f.ok(f.post("/discovery/messages", {"text": f"Go on {n}."}), 202)
        step(f)
    assert len(gave_up(f)) == 1 and told(f) == 1


def test_a_new_run_gets_what_is_left_with_the_persons_message(slow_analyst):
    f = slow_analyst
    for _ in range(4):
        step(f)
    assert len(gave_up(f)) == 1
    run = f.c.app.state.flow.live_run("demo", "analyst")
    f.c.portal.call(lambda: f.c.app.state.runs.stop("demo", run, by_moshpit=True))
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "analyst"), "no run")
    f.ok(f.post("/discovery/messages", {"text": "Go on."}), 202)
    nothing_on_its_way(f)
    mine = [t for r, t in f.script.calls if r == "analyst" and "Go on." in t]
    assert len(mine) == 1 and mine[0].startswith("Discovery for project") and autopilot.REMINDER in mine[0]


def test_a_reminder_that_cannot_start_a_run_says_why_at_the_give_up(slow_analyst):
    f = slow_analyst
    flow = f.c.app.state.flow
    run = flow.live_run("demo", "analyst")
    f.c.portal.call(lambda: f.c.app.state.runs.stop("demo", run, by_moshpit=True))
    f.until(lambda: not flow.live_run("demo", "analyst"), "no run")

    async def no_start(*args, **kw):
        raise autopilot.GateError(500, "NO_AGENT", "no agent for the analyst")

    flow._start = no_start
    for _ in range(5):
        step(f)
    assert len(gave_up(f)) == 1 and "no agent for the analyst" in gave_up(f)[0]


@pytest.fixture
def both_owe(flow, monkeypatch):
    """Autonomous, the flow on: the analyst and the architect both ended their turns without a word."""
    f = flow
    f.script.on.update({"analyst": silent, "architect": silent})
    autonomous(f)
    switch_on(monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: {"analyst", "architect"} <= {r for r, _ in f.script.calls}, "both ran")
    quiet(f)
    return f


def test_when_both_owe_something_each_step_reminds_both(both_owe):
    f = both_owe
    for n in (1, 2, 3):
        step(f)
        assert (len(reminded(f)), len(reminded(f, "architect"))) == (n, n)
    step(f)
    assert len(gave_up(f)) == 1


def test_the_architect_is_reminded_while_the_reminded_analyst_works(both_owe):
    f = both_owe
    release = threading.Event()

    async def slow(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = slow
    try:
        advance(f)
        f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "sent")
        f.until(lambda: reminded(f) and reminded(f, "architect"), "both reminded")
        advance(f)
        assert tries_stored(f) == 2 and gave_up(f) == []
    finally:
        release.set()


@pytest.mark.parametrize("role", ["analyst", "architect"])
def test_other_work_between_the_decision_and_the_send_stops_both_reminders(both_owe, role):
    f = both_owe
    run = f.c.app.state.runs.live["demo", f.c.app.state.flow.live_run("demo", role)]

    def starts_work(f):  # not by a reminder
        run.turn_active = True

    then(f, decide, starts_work)
    f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "looked")
    run.turn_active = False
    quiet(f)
    assert reminded(f) == reminded(f, "architect") == [] and tries_stored(f) == 0


def test_other_work_while_both_reminders_wait_stops_both(both_owe):
    f = both_owe
    mgr, tried = f.c.app.state.runs, set()
    run = mgr.live["demo", f.c.app.state.flow.live_run("demo", "analyst")]

    async def send_message(pid, run_id, text, *args, **kw):
        tried.add(run_id)
        raise RunError(409, "SEAT_PAUSED", "the seat is paused by a rate limit")

    mgr.send_message = send_message
    advance(f)
    f.until(lambda: len(tried) == 2, "both wait")
    run.turn_active = True
    f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "both are dropped")
    run.turn_active = False
    assert reminded(f) == reminded(f, "architect") == []
