"""`advance` reminds the lead of an autonomous project when it still owes the Discovery verdict and does nothing: at most
three times per round, never while it works, is held or waits for an answer. Then the give-up."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from moshpit import audit
from moshpit.flow import autopilot, discovery
from moshpit.gates import approvals
from moshpit.lead import CRASHED_GAVE_UP, SILENT_GAVE_UP
from moshpit.runs.manager import RunError
from tests.flow_env import _lead_script
from tests.test_autopilot_crew import decide, reminded, silent, slow_analyst, step, then, tries_stored  # noqa: F401
from tests.test_autopilot_crew import only_the_tests_steps  # noqa: F401  (autouse: no callers of moshpit's own)
from tests.test_autopilot_discovery import (advance, autonomous, flow, gave_up, nothing_on_its_way, switch_on,  # noqa: F401
                                            talk, turn_down, write)
from tests.waiting import hold_open


@pytest.fixture
def quiet_lead(flow, monkeypatch):  # noqa: F811
    """Autonomous, the flow on: the crew is done, the lead ended its turn without a verdict."""
    flow.script.on["lead"] = silent
    autonomous(flow)
    switch_on(monkeypatch)
    talk(flow, "verdict")
    nothing_on_its_way(flow)
    return flow


def lead(f):
    return next(v for v in f.c.app.state.runs.live.values() if v.lead)


def end_lead(f):
    f.c.portal.call(lambda: f.c.app.state.runs.stop("demo", lead(f).run_id, by_moshpit=True))
    mgr = f.c.app.state.runs
    f.until(lambda: not mgr.lead_runs("demo") and not mgr.role_ending("demo", "lead"), "the lead's end is stored")


def raised(f, role, gate="question", **payload):
    """An open approval that the role asked for."""
    flow = f.c.app.state.flow
    with flow.conn() as c:
        return approvals.raise_gate(c, flow.bus, "demo", gate, "Which one?", agent_id=agent(f, role),
                                    payload={"question": "Which one?", **payload}).approval["id"]


def lead_escalates(f, aid):
    write(f, f"UPDATE approval SET mode = 'lead' WHERE id = '{aid}'")
    flow = f.c.app.state.flow
    with flow.conn() as c:
        approvals.escalate(c, flow.bus, "demo", aid, decider_id=agent(f, "lead"), note="A person must say")


def lead_gives_up(f, reason="silent"):
    """The lead's run is over and moshpit gave up on the lead: it went silent or failed too often."""
    with f.c.app.state.flow.conn() as c:  # stored first: moshpit stores it as soon as the run is over
        audit.record(c, "demo", "gave up restarting lead", "run", lead(f).run_id, {"reason": reason, "restarts": 3},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    end_lead(f)


def card(f):
    a = f.get("/next").json()["action"]
    return a["title"], a["detail"]


def silent_mark(f):
    return f.sql("SELECT lead_silent FROM discovery")[0]["lead_silent"]


def agent(f, role):
    return f.sql(f"SELECT id FROM agent WHERE role_id = '{role}'")[0]["id"]


@pytest.mark.parametrize("lead_silent", [0, 1])
def test_a_lead_without_a_verdict_is_reminded_three_times_then_one_give_up(quiet_lead, lead_silent):
    f = quiet_lead
    write(f, f"UPDATE discovery SET lead_silent = {lead_silent}")  # 1: the asks ended, or the server restarted
    for n in (1, 2, 3):
        step(f)
        assert len(reminded(f, "lead")) == n and gave_up(f) == []
    assert "moshpit_verdict_write" in reminded(f, "lead")[0]
    for _ in range(3):
        step(f)
    assert len(reminded(f, "lead")) == 3 and len(gave_up(f)) == 1 and "lead" in gave_up(f)[0]
    assert reminded(f, "analyst") == reminded(f, "architect") == []
    assert {(r["actor_type"], r["actor_id"]) for r in f.sql(
        "SELECT actor_type, actor_id FROM audit_event WHERE action LIKE 'autopilot %'")} == {("moshpit", "moshpit")}


def test_an_open_page_hears_that_the_lead_is_asked_again(quiet_lead):
    f = quiet_lead
    write(f, "UPDATE discovery SET lead_silent = 1")
    q = f.c.portal.call(f.c.app.state.bus.subscribe)
    step(f)
    assert not silent_mark(f)
    f.until(lambda: any(q.get_nowait()["kind"] == "discovery" for _ in range(q.qsize())), "the page hears it")


def test_the_page_says_that_the_lead_did_not_answer_only_once_moshpit_gives_up(quiet_lead):
    f = quiet_lead
    write(f, "UPDATE discovery SET lead_silent = 1")  # as after a restart
    for _ in range(3):
        step(f)
        assert not silent_mark(f)
    assert "Lead did not answer" not in reminded(f, "lead")[0]
    step(f)
    assert len(gave_up(f)) == 1 and silent_mark(f)


def test_a_verdict_after_a_reminder_ends_the_reminders(quiet_lead):
    f = quiet_lead
    f.script.on["lead"] = _lead_script
    step(f)
    assert len(reminded(f, "lead")) == 1  # before the wait: without a reminder no verdict comes
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
    nothing_on_its_way(f)
    step(f)
    assert len(reminded(f, "lead")) == 1 and gave_up(f) == [] and len(f.approvals("phase")) == 1


def test_with_no_lead_run_the_reminder_starts_one(quiet_lead):
    f = quiet_lead
    end_lead(f)
    f.script.on["lead"] = _lead_script
    step(f)
    assert len(reminded(f, "lead")) == 1
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
    assert len(reminded(f, "lead")) == 1 and gave_up(f) == []


@pytest.mark.parametrize("state", ["turn", "queued", "starting", "handoff wanted", "handoff under way", "restart waits",
                                   "seat paused"])
def test_a_lead_that_works_or_comes_back_is_not_reminded(quiet_lead, state):
    f = quiet_lead
    mgr, lv = f.c.app.state.runs, lead(f)
    entry = SimpleNamespace(project_id="demo", agent_id=lv.agent_id, lead=True, refs=[], run_id="lead.99", task_id=None)
    put, take = {
        "turn": (lambda: setattr(lv, "turn_active", True), lambda: setattr(lv, "turn_active", False)),
        "queued": (lambda: mgr.queue.append(entry), lambda: mgr.queue.remove(entry)),
        "starting": (lambda: mgr._starting.update({1: entry}), lambda: mgr._starting.pop(1)),
        "handoff wanted": (lambda: setattr(lv, "handoff_wanted", True), lambda: setattr(lv, "handoff_wanted", False)),
        "handoff under way": (lambda: mgr.switching.update(demo=lv.run_id), lambda: mgr.switching.pop("demo")),
        "restart waits": (lambda: mgr._restarting.update(x="demo"), lambda: mgr._restarting.pop("x")),
        "seat paused": (lambda: mgr.seats.setdefault(lv.seat_key, {}).update(paused_until=mgr._clock() + 9999),
                        lambda: mgr.seats[lv.seat_key].pop("paused_until")),
    }[state]
    f.c.portal.call(put)  # on moshpit's loop: not in the middle of its work at the end of the lead's turn
    try:
        for _ in range(4):
            advance(f)
        assert f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'") == [] and gave_up(f) == []
    finally:
        take()
    step(f)
    assert len(reminded(f, "lead")) == 1


def test_no_give_up_while_the_lead_works_on_the_last_reminder(quiet_lead):
    f = quiet_lead
    for _ in range(2):
        step(f)
    release = threading.Event()

    async def slow(client, text, tools):
        await hold_open(release)

    f.script.on["lead"] = slow
    try:
        advance(f)
        f.until(lambda: len(reminded(f, "lead")) == 3, "the last reminder")
        f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "sent")
        advance(f)
        assert len(reminded(f, "lead")) == 3 and gave_up(f) == []
    finally:
        release.set()


@pytest.mark.parametrize("hold", ["paused", "stopped", "cut", "cut on its way", "asked", "asked and waits",
                                  "escalated question", "escalated gate"])
def test_a_held_lead_is_not_reminded(quiet_lead, hold):
    f = quiet_lead
    if hold == "paused":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "a break"}))
    elif hold == "stopped":
        f.ok(f.post(f"/runs/{lead(f).run_id}/stop"), 202)
        f.until(lambda: not f.c.app.state.runs.lead_runs("demo"), "no lead")
    elif hold == "cut":
        write(f, "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
                 f" detail, created_at) VALUES ('cut-1', 'demo', '2026-01-01', 'human', 'local', 'cut a turn', 'run',"
                 f" '{lead(f).run_id}', '{{}}', '2026-01-01')")
    elif hold == "cut on its way":  # stored only once the CLI has answered
        lead(f).cut_by_person = True
    elif hold == "asked":
        raised(f, "lead", blocking=True)
    elif hold == "asked and waits":  # moshpit_ask
        raised(f, "lead", "stuck")
    elif hold == "escalated question":
        lead_escalates(f, raised(f, "analyst", "stuck"))
    else:
        lead_escalates(f, raised(f, "analyst", "phase", phase_id="discovery"))
    for _ in range(4):
        step(f)
    assert reminded(f, "lead") == [] and gave_up(f) == []


def test_a_lead_moshpit_gave_up_on_is_not_reminded_until_a_person_starts_it(quiet_lead):
    f, shown = quiet_lead, ("The lead stopped. Start the lead.", SILENT_GAVE_UP)
    lead_gives_up(f)
    for _ in range(4):
        step(f)
    assert reminded(f, "lead") == [] and gave_up(f) == [] and f.c.app.state.runs.lead_runs("demo") == []
    assert card(f) == shown
    f.ok(f.post("/lead"))  # a person's start clears the give-up
    nothing_on_its_way(f)
    step(f)
    assert len(reminded(f, "lead")) == 1 and card(f) != shown


@pytest.mark.parametrize("reason, said", [("silent", SILENT_GAVE_UP), ("crashed", CRASHED_GAVE_UP)])
def test_the_card_says_the_lead_stopped_while_only_its_verdict_is_missing(quiet_lead, reason, said):
    f = quiet_lead
    lead_gives_up(f, reason)
    assert card(f) == ("The lead stopped. Start the lead.", said)


def test_the_silent_give_up_is_not_the_card_while_the_crew_owes_its_part(quiet_lead):
    f = quiet_lead
    lead_gives_up(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.set_state(c, flow.project(c, "demo"), flow.bus, stage="working")
    assert card(f)[1] != SILENT_GAVE_UP


def test_the_verdict_is_not_asked_of_a_lead_moshpit_gave_up_on(quiet_lead):
    f = quiet_lead
    lead_gives_up(f)
    flow = f.c.app.state.flow
    write(f, "UPDATE discovery SET lead_silent = 0")
    f.c.portal.call(flow._ask_for_verdict, "demo", "Give your verdict.")
    assert f.c.app.state.runs.lead_runs("demo") == [] and silent_mark(f) == 1
    said = f.sql("SELECT action FROM audit_event WHERE action IN ('lead did not answer', 'verdict not asked')")
    assert [r["action"] for r in said] == ["verdict not asked"]


def test_what_is_missing_says_that_the_lead_stopped_not_that_it_did_not_answer(quiet_lead):
    f = quiet_lead
    write(f, "UPDATE discovery SET lead_silent = 1")
    lead_gives_up(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        missing = autopilot.discovery_gate(flow, c, "demo")
    assert "the lead stopped and was not started again" in missing and "did not answer" not in missing


def test_a_proposal_the_given_up_lead_was_not_told_of_is_told_after_a_persons_start(quiet_lead):
    f = quiet_lead
    lead_gives_up(f)
    flow = f.c.app.state.flow
    text = "Apply proposal P-9."

    async def tell():
        flow._later(flow._tell_lead_proposal, "demo", "P-9", text)

    f.c.portal.call(tell)
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_tell_lead_proposal'"), "the step is kept")
    assert f.c.app.state.runs.lead_runs("demo") == []
    f.ok(f.post("/lead"))
    f.until(lambda: not f.sql("SELECT 1 FROM held_step WHERE step = '_tell_lead_proposal'"), "the step ran")
    nothing_on_its_way(f)
    assert sum(t.count(text) for r, t in f.script.calls if r == "lead") == 1


@pytest.mark.parametrize("asker", ["lead", "analyst", "analyst, escalated by the lead"])
@pytest.mark.parametrize("gate, payload", [("question", {"blocking": False}), ("stuck", {"number": 1})],
                         ids=["not blocking", "in a list"])
def test_a_question_nobody_waits_for_does_not_hold_the_reminder(quiet_lead, gate, payload, asker):
    f = quiet_lead
    aid = raised(f, asker.split(",")[0], gate, **payload)
    if "escalated" in asker:
        lead_escalates(f, aid)
    step(f)
    assert len(reminded(f, "lead")) == 1


def test_an_answered_question_of_the_lead_holds_no_longer(quiet_lead):
    f = quiet_lead
    aid = raised(f, "lead", blocking=True)
    step(f)
    assert reminded(f, "lead") == []
    write(f, f"UPDATE approval SET status = 'approved' WHERE id = '{aid}'")
    step(f)
    assert len(reminded(f, "lead")) == 1


def test_while_the_crew_owes_something_only_the_crew_is_reminded(quiet_lead):
    f = quiet_lead
    f.script.on["architect"] = silent
    discovery.estimate_path(f.repo).unlink()
    step(f)
    assert len(reminded(f, "architect")) == 1 and reminded(f, "lead") == []


def test_a_new_round_starts_the_leads_count_again(flow, monkeypatch):  # noqa: F811
    f = flow
    autonomous(f)
    switch_on(monkeypatch)
    talk(f)
    with f.c.app.state.flow.conn() as c:  # three reminders used in the round before
        for n in range(3):
            autopilot.try_failed(c, "demo", "discovery_lead", f"old {n}", "reminded")
        c.commit()
        assert autopilot.tries(c, "demo", "discovery_lead") == 3
    turn_down(f, "send back")
    nothing_on_its_way(f)
    with f.c.app.state.flow.conn() as c:
        assert autopilot.tries(c, "demo", "discovery_lead") == 0


@pytest.mark.parametrize("how", ["refused", "never taken"])
def test_a_reminder_the_lead_did_not_get_is_named_at_the_give_up(quiet_lead, how):
    f = quiet_lead
    flow = f.c.app.state.flow

    async def ask(pid, text, **kw):
        if how == "refused":
            raise autopilot.GateError(404, "NO_LEAD_AGENT", "the project has no active lead agent")
        return True

    flow._ask_lead = ask
    for _ in range(5):
        step(f)
    why = "no active lead agent" if how == "refused" else "did not take the message"
    assert silent_mark(f)
    assert len(gave_up(f)) == 1 and "the lead could not be reminded: " in gave_up(f)[0] and why in gave_up(f)[0]
    assert len(f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'")) == 3


@pytest.fixture(params=["lead", "analyst"])
def waiting_reminder(request):
    """(flow, role, the event that lets it go): a rate limit comes just before the reminder, so its send waits."""
    f = request.getfixturevalue("quiet_lead" if request.param == "lead" else "slow_analyst")
    mgr, free, tried = f.c.app.state.runs, threading.Event(), []
    send = mgr.send_message

    async def send_message(pid, run_id, text, *args, **kw):
        if not free.is_set():
            tried.append(text)
            raise RunError(409, "SEAT_PAUSED", "the seat is paused by a rate limit")
        return await send(pid, run_id, text, *args, **kw)

    mgr.send_message = send_message
    first = tick(f)
    try:
        f.until(lambda: tried, "the reminder waits")
        yield f, request.param, free
    finally:
        free.set()
        first.result(30)


def tick(f):
    return f.c.portal.start_task_soon(autopilot.advance, f.c.app.state.flow, "demo")


def test_another_step_of_the_project_goes_on_while_a_reminder_waits(waiting_reminder):
    f, role, free = waiting_reminder
    with ThreadPoolExecutor(1) as pool:
        try:
            assert pool.submit(f.post, "/design/start").result(10).status_code == 409  # refused at once: still Discovery
        finally:
            free.set()
    nothing_on_its_way(f)
    assert len(reminded(f, role)) == 1


def test_a_second_tick_does_not_send_a_waiting_reminder_again(waiting_reminder):
    f, role, free = waiting_reminder
    tick(f).result(10)
    free.set()
    nothing_on_its_way(f)
    assert len(reminded(f, role)) == 1
    assert len(f.sql("SELECT id FROM audit_event WHERE action = 'autopilot try failed'")) == 1


@pytest.fixture(params=["lead", "analyst"])
def owing(request):
    """(flow, role): the role owes something and nobody works."""
    return request.getfixturevalue("quiet_lead" if request.param == "lead" else "slow_analyst"), request.param


def gives_up(f):
    autopilot.give_up(f.c.app.state.flow, "demo", "discovery_gate", "nobody brings it", 3)


def pauses(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO dispatch_state (project_id, paused_by, paused_reason, paused_at)"
                  " VALUES ('demo', 'local', 'a break', '2026-01-01')")
        c.commit()


def server_stops(f):
    f.c.app.state.runs._closing = True


def signs_off(f):
    """A person ends Discovery themselves."""
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design'")
        c.commit()


def verdict_comes(f):
    """The lead calls its tool, which raises the gate, too."""
    return f.c.app.state.flow.verdict_write("demo", agent(f, "lead"), True, "Good.", ["none"])


def verdict_is_stored(f):
    """The same verdict before its gate is raised."""
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.write_verdict(c, flow.bus, flow.project(c, "demo"), True, "Good.", ["none"], actor_id=agent(f, "lead"),
                                then=lambda v: {"stage": "ready"})


@pytest.mark.parametrize("change", [gives_up, pauses, server_stops, signs_off])
def test_what_changes_between_the_decision_and_the_send_stops_the_reminder(owing, change):
    f, role = owing
    then(f, decide, change)
    nothing_on_its_way(f)
    assert reminded(f, role) == [] and tries_stored(f) == 0


@pytest.mark.parametrize("change, gates", [(verdict_comes, 1), (verdict_is_stored, 0)])
def test_a_verdict_between_the_decision_and_the_send_stops_the_reminder(quiet_lead, change, gates):
    f = quiet_lead
    then(f, decide, change)
    nothing_on_its_way(f)
    assert reminded(f, "lead") == [] and tries_stored(f) == 0
    assert len(f.approvals("phase")) == gates  # the look itself raises none


def test_a_give_up_while_the_reminder_waits_stops_it(waiting_reminder):
    f, role, free = waiting_reminder
    assert f.c.app.state.flow.step_on_way("demo")
    f.c.portal.call(gives_up, f)
    f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "the reminder is dropped")
    free.set()
    nothing_on_its_way(f)
    assert reminded(f, role) == []


@pytest.mark.parametrize("waiting_reminder", ["lead"], indirect=True)
def test_a_lead_moshpit_gives_up_on_while_its_reminder_waits_is_neither_reminded_nor_started(waiting_reminder):
    f, role, free = waiting_reminder
    lead_gives_up(f)
    free.set()
    f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "the reminder is dropped")
    nothing_on_its_way(f)
    assert reminded(f, role) == [] and f.c.app.state.runs.lead_runs("demo") == []


def test_an_error_nobody_expected_reaches_the_page_and_the_give_up(owing):
    f, role = owing

    async def send_message(*args, **kw):
        raise RuntimeError("the pipe /home/someone/x broke")

    f.c.app.state.runs.send_message = send_message
    step(f)
    assert "The next step failed" in f.c.app.state.flow.step_error["demo"]
    for _ in range(3):
        step(f)
    assert len(gave_up(f)) == 1 and tries_stored(f) == 3
    assert f"the {role} could not be reminded: an unexpected error (RuntimeError)" in gave_up(f)[0]


@pytest.mark.parametrize("who", ["a person", "nobody"])
def test_a_start_that_has_to_wait_ends_the_give_up_and_the_kept_proposal_reaches_the_lead_once(quiet_lead, who):
    f = quiet_lead
    lead_gives_up(f)
    flow, mgr = f.c.app.state.flow, f.c.app.state.runs
    text = "Apply proposal P-9."

    async def tell():
        flow._later(flow._tell_lead_proposal, "demo", "P-9", text)

    f.c.portal.call(tell)
    kept = "SELECT 1 FROM held_step WHERE step = '_tell_lead_proposal'"
    f.until(lambda: f.sql(kept), "the step is kept")
    write(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")  # no free slot
    assert f.get("").json()["stopped"] == SILENT_GAVE_UP
    if who == "a person":
        f.ok(f.post("/lead"))
    else:
        f.c.portal.call(mgr.start_lead, "demo")  # such as a restart or an approval: nobody asked
    assert mgr.lead_coming("demo") and mgr.lead_runs("demo") == []
    assert f.get("").json()["stopped"] != SILENT_GAVE_UP and f.sql(kept)  # a lead is coming
    flow.max_tries = 2  # an ask of the lead that only waits would use the step up
    f.c.portal.call(flow._replay_held)  # another replay while the start still waits
    assert f.sql(kept)

    async def free_a_slot():
        with flow.conn() as c:
            c.execute("UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
            c.commit()
        await mgr._drain()

    f.c.portal.call(free_a_slot)
    f.until(lambda: mgr.lead_runs("demo") and not f.sql(kept), "the lead is up and was told")
    nothing_on_its_way(f)
    assert sum(t.count(text) for r, t in f.script.calls if r == "lead") == 1
