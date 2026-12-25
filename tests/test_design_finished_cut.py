"""A turn a person cut records no finished design version."""

import asyncio
import threading

import pytest

from tests.test_design_finished import flow, draws, autonomous, markers, designer, start, turn_over, stop  # noqa: F401  (flow is a fixture)
from tests.waiting import hold_open


@pytest.mark.parametrize("cut", ["interrupt", "redirect"])
def test_a_turn_a_person_cut_marks_nothing_and_the_next_one_does(flow, cut):
    f = flow
    autonomous(f)
    release, second, held = threading.Event(), threading.Event(), []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release if len(held) == 1 else second)

    f.script.on["designer"] = slow
    f.c.app.state.flow.feasibility_delay_s = 0  # the architect's turn ends while the designer's is held
    run = start(f)
    assert f.until(lambda: held, "turn held")
    f.until(lambda: f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                          " WHERE a.role_id = 'architect' AND r.project_id = 'demo' AND r.created_at >="
                          " (SELECT MAX(created_at) FROM design_version)"), "architect asked")
    f.until(lambda: f.sql("SELECT status FROM agent WHERE role_id = 'architect'")[0]["status"] == "waiting", "answered")
    body = {"text": "stop that"} if cut == "redirect" else None
    f.ok(f.post(f"/runs/{run}/{cut}", body), 202)
    release.set()  # the cut turn ends now
    if cut == "interrupt":
        turn_over(f)
        autonomous(f)  # no switch: it was autonomous already
        assert markers(f) == []
        f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []  # the cut turn is over and recorded nothing
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")
    assert markers(f) == [("v1", run)]
    assert len([c for c in f.script.calls if c[0] == "designer"]) == 2


def test_a_redirect_whose_turn_end_comes_first_marks_nothing(flow):
    """The cut turn can end before the message is queued: then nothing waits in the outbox at its end."""
    f = flow
    autonomous(f)
    mgr = f.c.app.state.runs
    release, second, held = threading.Event(), threading.Event(), []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release if len(held) == 1 else second)

    f.script.on["designer"] = slow
    run = start(f)
    assert f.until(lambda: held, "turn held")
    real = mgr.adapter.interrupt

    async def over_at_once(handle):  # the adapter is the boundary: its turn end is handled before it returns
        await real(handle)
        release.set()
        while mgr.live[("demo", run)].turn_active:
            await asyncio.sleep(0.01)

    mgr.adapter.interrupt = over_at_once
    f.ok(f.post(f"/runs/{run}/redirect", {"text": "stop that"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")


def test_an_interrupt_between_turns_does_not_void_the_next_one(flow):
    f = flow
    autonomous(f)

    async def later(client, text, tools):
        if "draw now" in text:
            await draws(client, text, tools)

    f.script.on["designer"] = later
    run = start(f)
    turn_over(f)
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    f.ok(f.post(f"/runs/{run}/messages", {"text": "draw now"}), 202)
    f.until(lambda: markers(f), "marked")
