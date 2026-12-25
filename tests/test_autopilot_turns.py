"""The autonomous flow counts every designer run that gave no finished version as a failed try: at the end of a
turn, at a crash and at a start that fails."""

import asyncio
import json
import threading

import pytest

from moshpit.flow import autopilot
from moshpit.workers.base import AuthStatus
from tests.fakes import result_msg
from tests.test_autopilot_advance import advance, auto, designers, draws, flow, rows  # noqa: F401
from tests.waiting import hold_open


def status(f, role="designer"):
    return f.sql("SELECT status FROM agent WHERE role_id = ?", role)[0]["status"]


def run_over(f):
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "designer run over")


def tries(f):
    return [json.loads(r["detail"])["reason"] for r in f.sql(
        "SELECT detail FROM audit_event WHERE action = 'autopilot try failed' ORDER BY id")]


def finish(f):
    f.script.on["designer"] = draws
    advance(f)
    f.until(lambda: status(f) == "stopped", "moshpit stopped the designer")


def test_a_finished_turn_stops_the_designer_and_is_no_try(auto):
    f = auto
    finish(f)
    assert tries(f) == []
    assert f.sql("SELECT 1 FROM stop_work") == []  # not a person's stop


@pytest.mark.parametrize("ends", ["no screen", "error", "done without a screen"])
def test_a_turn_without_a_finished_version_is_a_try(auto, ends):
    f = auto
    if ends == "error":
        script = f.sdk.behavior

        async def fails(client, text):
            async for m in script(client, text):
                if type(m).__name__ != "ResultMessage":
                    yield m
            yield result_msg(subtype="error_during_execution", is_error=True)

        f.sdk.behavior = fails
    elif ends == "done without a screen":
        async def done(client, text, tools):
            await tools.done("nothing", [])

        f.script.on["designer"] = done
    advance(f)
    f.until(lambda: tries(f) and status(f) != "waiting", "counted")
    run_over(f)
    assert len(tries(f)) == 1


@pytest.mark.parametrize("who", ["cut by a person", "question to the PO", "open question"])
def test_a_turn_that_waits_or_was_cut_is_left_alone(auto, who):
    f = auto
    release, held = threading.Event(), []
    mgr = f.c.app.state.runs
    mgr.ask_wait_s = 0.01

    async def works(client, text, tools):
        held.append(text)
        if who == "question to the PO":
            await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True)
        elif who == "open question":
            await tools.ask("Which grid?", ["a", "b"], "a")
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


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_the_designer_stays(auto, monkeypatch, off):
    f = auto
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    f.script.on["designer"] = draws
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: status(f) == "waiting", "turn over")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert status(f) == "waiting" and tries(f) == []


async def crashes(client, text, tools):
    raise RuntimeError("the worker fell over")


def gave_up(f):
    return [(s, d["tries"]) for s, d in rows(f, "autopilot gave up")]


def three_then_give_up(f):
    for n in range(1, 4):
        advance(f)
        f.until(lambda: len(tries(f)) == n, f"try {n}")
        f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer", or_idle=True), "run over")
    advance(f)
    advance(f)
    assert designers(f) == 3
    assert gave_up(f) == [("design", 3)]


def test_a_crashing_designer_is_tried_three_times(auto):
    f = auto
    f.script.on["designer"] = crashes
    three_then_give_up(f)


def test_a_start_that_fails_from_the_queue_is_tried_three_times(auto):
    f = auto
    mgr = f.c.app.state.runs

    async def refused(seat):
        return AuthStatus(False, None, "not logged in")

    mgr.auth_check, mgr.adapter.check = True, refused
    for n in range(1, 4):
        mgr.global_cap = 0  # no free slot: the run waits in the queue
        advance(f)
        assert len(tries(f)) == n - 1
        mgr.global_cap = None
        f.c.portal.call(mgr.wake_queue)
        f.until(lambda: len(tries(f)) == n, f"try {n}")
    advance(f)
    assert gave_up(f) == [("design", 3)]


@pytest.mark.parametrize("off", ["switch off", "supervised", "another role"])
def test_a_crash_outside_the_designers_autonomous_runs_is_not_counted(auto, monkeypatch, off):
    f = auto
    mgr = f.c.app.state.runs
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    elif off == "supervised":
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    role = "architect" if off == "another role" else "designer"
    f.script.on[role] = crashes
    agent = f.sql("SELECT id FROM agent WHERE role_id = ?", role)[0]["id"]
    for (project, run) in [k for k, lv in list(mgr.live.items()) if lv.agent_id == agent]:
        f.ok(f.post(f"/runs/{run}/stop"), 202)
        f.until(lambda: (project, run) not in mgr.live, "old run over")
    run = f.c.portal.call(mgr.start_phase_run, "demo", agent, "go")["id"]
    f.until(lambda: ("demo", run) not in mgr.live, "crashed")
    assert f.sql("SELECT status FROM run WHERE id = ?", run)[0]["status"] == "failed"
    assert tries(f) == []


def test_an_error_turn_and_the_crash_of_the_same_run_are_one_try(auto):
    f = auto

    async def fails(client, text):
        async for m in script(client, text):
            if type(m).__name__ == "ResultMessage":
                yield result_msg(subtype="error_during_execution", is_error=True)
                raise RuntimeError("and then it fell over")
            yield m

    script = f.sdk.behavior
    f.sdk.behavior = fails
    advance(f)
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer", or_idle=True), "run over")
    assert len(tries(f)) == 1
