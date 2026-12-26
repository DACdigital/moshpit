"""A handoff that gives no fresh run, a count that cannot be stored, and a turn that ends in an error after a screen."""

import asyncio
import threading
from pathlib import Path
import pytest
from tests.fakes import result_msg
from tests.test_autopilot_advance import MOCKUP, advance, auto, designers, draws, flow  # noqa: F401
from tests.waiting import hold_open, until_async
from tests.test_autopilot_failed_runs import crashes
from tests.test_autopilot_turns import status, tries


def over(f):
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                          " AND ended_at IS NOT NULL"), "run over")
    f.c.portal.call(asyncio.sleep, 0.2)


def sql_now(f, *statements):
    with f.c.app.state.flow.conn() as c:
        for s in statements:
            c.execute(s)
        c.commit()


@pytest.mark.parametrize("why, counted", [("unreadable note", 1), ("error", 1), ("a person stopped the designer", 0)])
def test_a_handoff_with_no_fresh_run_is_a_try_unless_a_person_stopped_it(auto, why, counted):
    f = auto
    mgr = f.c.app.state.runs
    f.sdk.contexts = [{"totalTokens": 90_000, "maxTokens": 100_000, "percentage": 90.0}]  # the context is full
    if why == "error":
        sql_now(f, "CREATE TRIGGER no_handoff BEFORE INSERT ON run_event WHEN NEW.payload LIKE '%handoff%'"
                   " AND NEW.payload LIKE '%\"to\"%' BEGIN SELECT RAISE(ABORT, 'boom'); END")

    async def hands_off(client, text, tools):
        await tools.handoff("goal: x. done: y. next: z.")
        if why == "unreadable note":
            for lv in mgr.live.values():
                if lv.note_path:
                    Path(lv.note_path).write_bytes(b"\xff\xfe")
        elif why == "a person stopped the designer":
            sql_now(f, "INSERT OR IGNORE INTO stop_work (project_id, work, stopped_at) SELECT 'demo', id,"
                       " '2026-01-01T00:00:00+00:00' FROM agent WHERE project_id = 'demo' AND role_id = 'designer'")

    f.script.on["designer"] = hands_off
    advance(f)
    over(f)
    assert f.sql("SELECT exit_reason FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                 )[0]["exit_reason"] == "handoff"
    assert len(tries(f)) == counted and designers(f) == 1


def test_a_count_that_cannot_be_stored_does_not_stop_the_run_from_ending(auto):
    f = auto
    sql_now(f, "CREATE TRIGGER no_try BEFORE INSERT ON audit_event WHEN NEW.action = 'autopilot try failed'"
               " BEGIN SELECT RAISE(ABORT, 'boom'); END")
    f.script.on["designer"] = crashes
    advance(f)
    over(f)
    assert status(f) == "failed" and tries(f) == []


def test_an_error_turn_with_a_screen_is_a_try_not_a_finished_version(auto):
    f = auto
    script = f.sdk.behavior

    async def ends_in_error(client, text):
        async for m in script(client, text):
            if type(m).__name__ == "ResultMessage":
                m = result_msg(subtype="error_during_execution", is_error=True)
            yield m


    f.sdk.behavior = ends_in_error
    f.script.on["designer"] = draws
    advance(f)
    over(f)
    assert len(tries(f)) == 1
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'finished design version'") == []


def test_the_queue_goes_on_when_a_count_cannot_be_stored(auto):
    f = auto
    mgr = f.c.app.state.runs
    sql_now(f, "CREATE TRIGGER no_try BEFORE INSERT ON audit_event WHEN NEW.action = 'autopilot try failed'"
               " BEGIN SELECT RAISE(ABORT, 'boom'); END")
    release = threading.Event()

    async def fails_when_released(client, text, tools):
        await hold_open(release)
        raise RuntimeError("the worker fell over")

    f.script.on["designer"] = fails_when_released
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'architect'")[0]["id"]
    for (project, run) in [k for k, lv in list(mgr.live.items()) if lv.agent_id == agent]:
        f.ok(f.post(f"/runs/{run}/stop"), 202)
        f.until(lambda: (project, run) not in mgr.live, "old run over")
    advance(f)
    mgr.global_cap = len(mgr.live)  # full: the next run waits in the queue
    f.c.portal.call(mgr.start_phase_run, "demo", agent, "go")
    assert mgr.queue
    release.set()
    f.until(lambda: not mgr.queue, "the queue went on")


@pytest.mark.parametrize("drawn", [False, True])
def test_a_designer_that_writes_no_handoff_note_is_stopped_and_judged(auto, drawn):
    f = auto
    f.sdk.contexts = [{"totalTokens": 90_000, "maxTokens": 100_000, "percentage": 90.0}]  # the context is full
    asked = []

    async def never_hands_off(client, text, tools):
        asked.append(text)
        if drawn and len(asked) == 1:
            await draws(client, text, tools)

    f.script.on["designer"] = never_hands_off
    advance(f)
    over(f)
    assert len(asked) == 3 and status(f) == "stopped"  # the prompt and two requests for the note
    assert len(tries(f)) == (0 if drawn else 1)
    assert bool(f.sql("SELECT 1 FROM audit_event WHERE action = 'design version finished'")) is drawn


def test_done_after_every_save_was_refused_is_a_try_and_the_designer_starts_again(auto):
    f = auto

    async def blocked(client, text, tools):
        with pytest.raises(Exception, match="screen id"):
            await tools.design_write("Home Page", MOCKUP, "Home")
        await tools.done("Blocked: no screens saved", [])

    f.script.on["designer"] = blocked
    advance(f)
    over(f)
    assert f.sql("SELECT status FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                 )[0]["status"] == "finished"
    assert tries(f) == ["the designer's turn ended without a screen. It said: Blocked: no screens saved"]
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'design version finished'") == []
    advance(f)
    assert designers(f) == 2


@pytest.mark.parametrize("drawn", [False, True])
def test_done_with_a_turn_that_never_ends_is_judged_when_moshpit_closes_the_run(auto, drawn):
    f = auto
    f.c.app.state.runs.done_grace = 0.2
    release = threading.Event()

    async def hangs(client, text, tools):
        if drawn:
            await draws(client, text, tools)
        await tools.done("drawn" if drawn else "Blocked: no screens saved", [])
        await hold_open(release)  # an interrupt is ignored too

    f.script.on["designer"] = hangs
    advance(f)
    try:
        over(f)
        assert len(tries(f)) == (0 if drawn else 1)
        assert bool(f.sql("SELECT 1 FROM audit_event WHERE action = 'design version finished'")) is drawn
    finally:
        release.set()


def test_a_run_a_person_stopped_in_its_turn_is_not_a_try(auto):
    f = auto
    held = []

    async def works(client, text, tools):
        held.append(text)
        await until_async(lambda: client.interrupted, "the stop interrupts the turn")  # then the turn ends

    f.script.on["designer"] = works
    advance(f)
    f.until(lambda: held, "turn")
    f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/stop"), 202)
    over(f)
    assert tries(f) == []


def test_a_done_run_a_person_cut_is_not_judged_when_moshpit_closes_it(auto):
    f = auto
    f.c.app.state.runs.done_grace = 0.2
    release, held = threading.Event(), []

    async def hangs(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await until_async(lambda: client.interrupted, "the person cut the turn")
        await tools.done("drawn", [])  # after the cut: no race with the close
        await hold_open(release)

    f.script.on["designer"] = hangs
    advance(f)
    f.until(lambda: held, "drawn")
    try:
        f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/interrupt"), 202)
        over(f)
        assert tries(f) == []
        assert f.sql("SELECT 1 FROM audit_event WHERE action = 'design version finished'") == []
    finally:
        release.set()


def test_the_designers_own_words_are_the_reason_of_the_try(auto):
    f = auto

    async def blocked(client, text, tools):
        await tools.done("Blocked: the save of /home/someone/x.html was refused", [])

    f.script.on["designer"] = blocked
    advance(f)
    over(f)
    [reason] = tries(f)
    assert reason.startswith("the designer's turn ended without a screen. It said: Blocked: the save of")
    assert "/home/" not in reason
