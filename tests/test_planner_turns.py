"""What is sent to a planner or po-agent run around its last turn is delivered or refused, never dropped."""

import asyncio
from functools import partial
import threading

import pytest

from moshpit import stops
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
    f.c.portal.call(partial(mgr.redirect, person=True), "demo", rid, "do B instead")
    assert sent == ["do B instead"] and mgr.outbox("demo", rid) == []
    go.set()


def test_a_redirect_whose_interrupt_fails_sends_nothing_later(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)

    async def broken(*a, **k):
        raise RuntimeError("no interrupt")
    monkeypatch.setattr(mgr.adapter, "interrupt", broken)
    with pytest.raises(RuntimeError):
        f.c.portal.call(partial(mgr.redirect, person=True), "demo", rid, "do B instead")
    assert mgr.outbox("demo", rid) == []
    go.set()
    f.until(lambda: not mgr.turn_active("demo", rid), "the turn ended")
    assert len(prompts) == 1


@pytest.mark.parametrize("how", ["stop", "kill"])
def test_a_note_waiting_when_a_person_stops_the_planner_is_kept(acc, how):
    f = acc
    prompts, go, mgr, rid = working_planner(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        stops.keep(c, "demo", "planner_note", ["demo", "KEPT-NOTE"])
        c.commit()
    f.ok(f.post(f"/runs/{rid}/stop") if how == "stop" else f.c.post("/v1/stop-all"), 202 if how == "stop" else 200)
    go.set()
    f.until(ended(f, "planner", 1), "the planner was stopped")
    f.ok(f.post("/planning/start"), 201)  # the person's own start
    f.until(lambda: any("KEPT-NOTE" in p for p in prompts) and not kept(f), "the next planner has the note")


def test_a_stopping_run_gets_no_kept_note(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)
    lv, flow, sent = mgr.live[("demo", rid)], f.c.app.state.flow, []

    async def send(handle, text):
        sent.append(text)
    monkeypatch.setattr(mgr.adapter, "send", send)
    with flow.conn() as c:
        stops.keep(c, "demo", "planner_note", ["demo", "KEPT-NOTE"])
        c.commit()
    lv.turn_active, lv.exit_reason = False, "stopped"
    f.c.portal.call(flow.deliver_planner_notes, "demo", rid)
    assert sent == [] and len(kept(f)) == 1
    lv.turn_active, lv.exit_reason = True, None
    go.set()


def test_an_answer_given_while_the_seat_is_paused_is_sent_when_it_resumes(acc):
    f = acc
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    mgr = f.c.app.state.runs
    rid = f.until(lambda: runs_of(f, "planner"), "planner started")[0]["id"]
    f.until(lambda: prompts and not mgr.turn_active("demo", rid), "its turn is over")
    seat_key = mgr.live[("demo", rid)].seat_key
    release = asyncio.Event()

    async def wait(seconds):
        await release.wait()

    async def pause():
        mgr._sleep = wait
        await mgr._on_rate_limit(mgr.live[("demo", rid)], {"status": "rejected"})
    f.c.portal.call(pause)
    assert mgr.seat_paused(seat_key)
    f.c.portal.call(f.c.app.state.flow._to_planner, "demo", "KEPT-NOTE")
    assert len(prompts) == 1 and len(kept(f)) == 1

    async def resume():
        release.set()
    f.c.portal.call(resume)
    f.until(lambda: len(prompts) == 2 and "KEPT-NOTE" in prompts[1] and not kept(f), "sent at the resume")


def test_a_redirect_whose_interrupt_fails_says_the_text_was_dropped(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)

    async def broken(*a, **k):
        raise RuntimeError("no interrupt")
    monkeypatch.setattr(mgr.adapter, "interrupt", broken)
    with pytest.raises(RuntimeError):
        f.c.portal.call(partial(mgr.redirect, person=True), "demo", rid, "do B instead")
    rows = f.sql("SELECT payload FROM run_event WHERE run_id = ? AND payload LIKE '%message_withdrawn%'", rid)
    assert len(rows) == 1 and '"redirect"' in rows[0]["payload"]
    go.set()
