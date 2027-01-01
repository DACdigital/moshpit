"""A turn that did not end on its own records no finished design version."""

import asyncio
from functools import partial
import sqlite3
import threading

import pytest

from tests.test_design_finished import flow, draws, autonomous, markers, designer, start, turn_over, stop, turn_ended, run_over, switched_off  # noqa: F401  (flow is a fixture)
from tests.waiting import hold_open, until_async


@pytest.mark.usefixtures("switched_off")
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
    """The cut turn can end before the redirect returns: its message is queued first and starts the next turn."""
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
        while mgr.live[("demo", run)].turn_active and len(held) < 2:  # over, or the next one runs
            await asyncio.sleep(0.01)

    mgr.adapter.interrupt = over_at_once
    f.ok(f.post(f"/runs/{run}/redirect", {"text": "stop that"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")


@pytest.mark.usefixtures("switched_off")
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


@pytest.mark.parametrize("how", ["stop", "kill", "shutdown"])
def test_a_turn_moshpit_ended_early_marks_nothing(flow, how):
    f = flow
    autonomous(f)
    held = []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await until_async(lambda: client.interrupted, "interrupted")

    f.script.on["designer"] = slow
    run = start(f)
    assert f.until(lambda: held, "turn held")
    if how == "stop":
        stop(f, run)
    elif how == "kill":
        assert f.c.post("/v1/stop-all").status_code == 200
    else:
        f.c.portal.call(f.c.app.state.runs.stop_all)
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE id = ? AND project_id = 'demo' AND ended_at IS NOT NULL", run),
            "run ended")
    assert markers(f) == []


class BusyOnce(dict):
    """A turn end whose handling meets a busy database part way, once."""

    busy = True

    def get(self, key, default=None):
        if key == "context" and self.busy:
            self.busy = False
            raise sqlite3.OperationalError("database is locked")
        return super().get(key, default)


def test_a_cut_turn_stays_cut_when_its_turn_end_is_handled_again(flow):
    f = flow
    autonomous(f)
    mgr = f.c.app.state.runs
    mgr.db_retry_s = 0
    held, seen = [], []
    real = mgr.adapter.events

    async def events(handle):  # the adapter is the boundary: the designer's turn end meets the busy database
        async for ev in real(handle):
            if ev.kind == "turn_end" and held:
                ev.data = BusyOnce(ev.data)
                seen.append(ev.data)
            yield ev

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await until_async(lambda: client.interrupted, "interrupted")

    mgr.adapter.events = events
    f.script.on["designer"] = slow
    run = start(f)
    assert f.until(lambda: held, "turn held")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    turn_over(f)
    assert seen and not seen[0].busy
    assert markers(f) == []


def test_a_turn_with_an_unanswered_question_marks_nothing(flow):
    f = flow
    autonomous(f)
    f.c.app.state.runs.ask_wait_s = 0.01

    async def asks(client, text, tools):
        await draws(client, text, tools)
        await tools.ask("Which grid?", ["a", "b"], "a", "legal", why="The grid decides what gets built.",
                        option_effects=["a: build the a grid.", "b: build the b grid."])

    f.script.on["designer"] = asks
    run = start(f)
    turn_ended(f, run)
    assert markers(f) == []


@pytest.mark.parametrize("cut", ["interrupt", "redirect"])
@pytest.mark.parametrize("earlier", ["nothing cut before", "cut before"])
def test_a_cut_that_fails_changes_nothing(flow, monkeypatch, cut, earlier):
    f = flow
    autonomous(f)
    mgr = f.c.app.state.runs
    release, held = threading.Event(), []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release)

    f.script.on["designer"] = slow
    run = start(f)
    assert f.until(lambda: held, "turn held")
    real = mgr.adapter.interrupt

    async def boom(handle):
        raise RuntimeError("no")

    if earlier == "cut before":
        f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    monkeypatch.setattr(mgr.adapter, "interrupt", boom)
    with pytest.raises(RuntimeError):
        f.c.portal.call(mgr.interrupt, "demo", run) if cut == "interrupt" else \
            f.c.portal.call(partial(mgr.redirect, person=True), "demo", run, "stop that")
    monkeypatch.setattr(mgr.adapter, "interrupt", real)
    release.set()
    if earlier == "cut before":
        turn_over(f)  # a cut turn leaves the run open
    else:
        run_over(f, run)  # the turn ended on its own: moshpit stops the run
    assert markers(f) == ([] if earlier == "cut before" else [("v1", run)])


@pytest.mark.parametrize("cut", ["interrupt", "redirect"])
def test_a_cut_that_fails_after_the_next_turn_began_does_not_cut_that_turn(flow, monkeypatch, cut):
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
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)  # cut before

    async def boom(handle):  # the adapter is the boundary: it fails only after the cut turn gave way to the next
        release.set()
        if cut == "interrupt":
            await until_async(lambda: not mgr.live[("demo", run)].turn_active, "the cut turn is over")
            await mgr.send_message("demo", run, "go on", person=True)
        await until_async(lambda: len(held) == 2, "the next turn runs")
        raise RuntimeError("no")

    monkeypatch.setattr(mgr.adapter, "interrupt", boom)
    with pytest.raises(RuntimeError):
        f.c.portal.call(mgr.interrupt, "demo", run) if cut == "interrupt" else \
            f.c.portal.call(partial(mgr.redirect, person=True), "demo", run, "stop that")
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")


def test_a_designer_that_is_redirected_after_it_called_done_marks_nothing(flow):
    f = flow
    autonomous(f)
    release, held = threading.Event(), []

    async def finishes(client, text, tools):
        await draws(client, text, tools)
        await tools.done("drawn", [])
        held.append(text)
        await hold_open(release)

    f.script.on["designer"] = finishes
    run = start(f)
    assert f.until(lambda: held, "done called")
    f.ok(f.post(f"/runs/{run}/redirect", {"text": "stop that"}), 202)
    release.set()
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE id = ? AND project_id = 'demo' AND ended_at IS NOT NULL", run), "over")
    assert markers(f) == []
