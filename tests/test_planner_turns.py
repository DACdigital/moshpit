"""What is sent to a planner or po-agent run around its last turn is delivered or refused, never dropped."""

import asyncio
import threading

import pytest

from tests.test_acceptance import acc  # noqa: F401  (acc is a fixture)
from tests.flow_env import PLAN
from tests.test_idle_runs import actions, ended, runs_of
from tests.test_planner_notes import asking_planner, kept
from tests.waiting import hold_open


def saved_then_told(f, second_turn):
    """A planner that saves the plan, gets the rejection of its spec in the same turn, then does `second_turn`."""
    f.c.app.state.runs.idle_nudge = True
    prompts, go = [], threading.Event()

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.plan_write(PLAN)
            await hold_open(go)
        else:
            await second_turn(client, text, tools)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    gate = f.until(lambda: f.approvals("spec"), "spec gate")[0]
    f.ok(f.decide(gate["id"], "reject", note="say what x is"))
    f.until(lambda: kept(f), "the note waits for the turn end")
    go.set()
    return prompts


def test_a_planner_that_got_a_note_and_saved_nothing_is_nudged_and_ends_saying_so(acc):
    f = acc

    async def nothing(client, text, tools):
        return None
    prompts = saved_then_told(f, nothing)
    f.until(ended(f, "planner", 1), "planner run ended")
    assert len(prompts) == 3 and "say what x is" in prompts[1] and "moshpit_plan_write" in prompts[2]
    assert len(actions(f, "planner ended without a new plan")) == 1


def test_a_planner_that_saves_after_the_note_ends_without_a_nudge(acc):
    f = acc

    async def save(client, text, tools):
        await tools.plan_write(PLAN)
    prompts = saved_then_told(f, save)
    f.until(ended(f, "planner", 1), "planner run ended")
    assert len(prompts) == 2 and actions(f, "planner ended without a new plan") == []


def test_a_redirect_of_a_planner_that_saved_the_plan_is_delivered(acc):
    f, prompts = acc, []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            cut = asyncio.Event()
            interrupt = client.interrupt

            async def slow():  # the turn ends before the interrupt returns
                cut.set()
                await asyncio.sleep(0.3)
                await interrupt()
            client.interrupt = slow
            await tools.plan_write(PLAN)
            await cut.wait()
        else:
            await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: f.approvals("spec"), "the plan is saved")
    rid = runs_of(f, "planner")[0]["id"]
    f.ok(f.post(f"/runs/{rid}/redirect", {"text": "do B instead"}))
    f.until(lambda: len(prompts) == 2 and "do B instead" in prompts[1], "delivered")


def test_a_closing_po_agent_run_refuses_a_message(acc):
    f, release, closing = acc, threading.Event(), []
    f.c.app.state.runs.idle_nudge = True

    async def po(client, text, tools):
        if not closing:
            disconnect = client.disconnect

            async def slow():
                closing.append(True)
                await hold_open(release)
                await disconnect()
            client.disconnect = slow
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    f.until(lambda: closing, "the po-agent run is closing")
    rid = runs_of(f, "po-agent")[0]["id"]
    assert f.post(f"/runs/{rid}/messages", {"text": "too late"}).status_code == 409
    release.set()


def test_a_delivery_that_breaks_at_the_turn_end_does_not_keep_the_planner_run_open(acc, monkeypatch):
    f = acc

    async def broken(*a, **k):
        raise RuntimeError("broken")
    monkeypatch.setattr(f.c.app.state.flow, "deliver_planner_notes", broken)
    asking_planner(f, "batch")
    assert [r["status"] for r in runs_of(f, "planner")] == ["finished"]


def working_planner(f):
    """A planner in the middle of its first turn. Returns the prompts and the event that ends that turn."""
    prompts, go = [], threading.Event()

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await hold_open(go)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    mgr = f.c.app.state.runs
    rid = f.until(lambda: runs_of(f, "planner"), "planner started")[0]["id"]
    f.until(lambda: prompts, "in its turn")
    return prompts, go, mgr, rid


def test_a_redirect_is_sent_when_the_interrupt_leaves_no_turn_end_behind(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)
    sent = []

    async def silent(handle):
        mgr.live[("demo", rid)].turn_active = False

    async def send(handle, text):
        sent.append(text)
    monkeypatch.setattr(mgr.adapter, "interrupt", silent)
    monkeypatch.setattr(mgr.adapter, "send", send)
    f.c.portal.call(mgr.redirect, "demo", rid, "do B instead")
    assert sent == ["do B instead"] and mgr.outbox("demo", rid) == []
    go.set()


def test_a_redirect_whose_interrupt_fails_sends_nothing_later(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)

    async def broken(*a, **k):
        raise RuntimeError("no interrupt")
    monkeypatch.setattr(mgr.adapter, "interrupt", broken)
    with pytest.raises(RuntimeError):
        f.c.portal.call(mgr.redirect, "demo", rid, "do B instead")
    assert mgr.outbox("demo", rid) == []
    go.set()
    f.until(lambda: not mgr.turn_active("demo", rid), "the turn ended")
    assert len(prompts) == 1
