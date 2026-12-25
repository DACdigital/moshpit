"""A designer run that crashes or does not start is a failed try."""

import asyncio
import pytest
from moshpit.workers.base import AuthStatus
from tests.fakes import result_msg
from tests.test_autopilot_advance import advance, auto, designers, flow, rows  # noqa: F401
from tests.test_autopilot_turns import tries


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
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE id = ? AND project_id = 'demo' AND status = 'failed'", run),
            "crashed")
    f.c.portal.call(asyncio.sleep, 0.1)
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
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE agent_id = (SELECT id FROM agent WHERE role_id = 'designer')"
                          " AND ended_at IS NOT NULL"), "run over")
    f.until(lambda: tries(f), "counted")
    f.c.portal.call(asyncio.sleep, 0.1)
    assert len(tries(f)) == 1
