"""The designer runs moshpit's turn end leaves alone."""

import asyncio
import threading
import pytest
from tests.test_autopilot_advance import advance, auto, designers, flow  # noqa: F401
from tests.waiting import hold_open
from tests.test_autopilot_turns import tries


@pytest.mark.parametrize("who", ["cut by a person", "question to the PO", "open question"])
def test_a_turn_that_waits_or_was_cut_is_left_alone(auto, who):
    f = auto
    release, held = threading.Event(), []
    mgr = f.c.app.state.runs
    mgr.ask_wait_s = 0.01

    async def works(client, text, tools):
        held.append(text)
        if who == "question to the PO":
            await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True, "legal",
                               why="The colour decides the label.",
                               option_effects=["red: ship the red label.", "blue: ship the blue label."])
        elif who == "open question":
            await tools.ask("Which grid?", ["a", "b"], "a", "legal", why="The grid decides what gets built.",
                            option_effects=["a: build the a grid.", "b: build the b grid."])
        else:
            await hold_open(release)

    f.script.on["designer"] = works
    advance(f)
    f.until(lambda: held, "turn")
    run = f.c.app.state.flow.live_run("demo", "designer")
    if who == "cut by a person":
        f.ok(f.post(f"/runs/{run}/interrupt"), 202)
        release.set()
    f.until(lambda: not mgr.live[("demo", run)].turn_active, "turn over")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert tries(f) == []
    assert f.c.app.state.flow.live_run("demo", "designer") == run


@pytest.mark.parametrize("meanwhile", ["a message started a turn", "the run called done"])
def test_moshpits_stop_leaves_a_run_that_moved_on(auto, meanwhile):
    f = auto
    mgr, flow = f.c.app.state.runs, f.c.app.state.flow
    release, held = threading.Event(), []

    async def works(client, text, tools):
        held.append(text)
        await hold_open(release)

    f.script.on["designer"] = works
    advance(f)
    f.until(lambda: held, "turn")
    run = flow.live_run("demo", "designer")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)  # a cut turn leaves the run waiting
    release.set()
    f.until(lambda: not mgr.live[("demo", run)].turn_active, "turn over")
    release.clear()

    async def both():
        flow.on_design_turn_end("demo", run)  # the stop is scheduled, not yet run
        if meanwhile == "the run called done":
            mgr.live[("demo", run)].done = True
        else:
            await mgr.send_message("demo", run, "one more thing")
        await asyncio.sleep(0.2)
        return mgr.live[("demo", run)].exit_reason

    try:
        assert f.c.portal.call(both) is None
    finally:
        release.set()


def test_another_roles_turn_is_not_the_designers(auto):
    f = auto
    mgr = f.c.app.state.runs
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["designer"] = held
    advance(f)  # a version without a finished mark exists
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'architect'")[0]["id"]
    for (project, run) in [k for k, lv in list(mgr.live.items()) if lv.agent_id == agent]:
        f.ok(f.post(f"/runs/{run}/stop"), 202)
        f.until(lambda: (project, run) not in mgr.live, "old run over")

    async def answers(client, text, tools):
        pass

    f.script.on["architect"] = answers
    run = f.c.portal.call(mgr.start_phase_run, "demo", agent, "go")["id"]
    f.until(lambda: f.sql("SELECT status FROM agent WHERE id = ? AND project_id = 'demo'", agent)[0]["status"]
            == "waiting", "idle")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert tries(f) == [] and ("demo", run) in mgr.live
    release.set()


def test_no_run_is_started_beside_one_that_is_counted_and_still_ending(auto, monkeypatch):
    f = auto
    mgr = f.c.app.state.runs
    release = threading.Event()
    real = mgr.adapter.events

    async def late_end(handle):
        async for ev in real(handle):
            if ev.kind == "finished" and handle.run_id.startswith("A-03"):  # the designer's
                await hold_open(release)
            yield ev

    async def done(client, text, tools):
        await tools.done("nothing", [])

    monkeypatch.setattr(mgr.adapter, "events", late_end)
    f.script.on["designer"] = done
    advance(f)
    try:
        f.until(lambda: tries(f), "counted while the run still ends")
        assert f.sql("SELECT status FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                     )[0]["status"] == "running"
        advance(f)
        assert designers(f) == 1
    finally:
        release.set()
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE ended_at IS NOT NULL AND agent_id = (SELECT id FROM agent WHERE"
                          " role_id = 'designer')"), "run ended")
    again = threading.Event()

    async def works(client, text, tools):
        await hold_open(again)

    f.script.on["designer"] = works
    advance(f)
    advance(f)  # the next try is at work: no third run
    assert designers(f) == 2
    again.set()
