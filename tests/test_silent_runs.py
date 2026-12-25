"""A live run with a turn on that sends no worker event for 15 minutes says "no sign of life since hh:mm" on its
card, in the runs list and on its page. It stays a running run. A run that waits for a person or for its usage
limit never says it."""

import asyncio

import pytest

from moshpit.api import project_detail
from moshpit.runs.routes import list_runs_data
from moshpit.workers.base import WorkerEvent
from tests.run_env import Env
from tests.test_runs import hang_behavior, run

KEY = ("demo", "A-05.1")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.sdk.behavior = hang_behavior()
    yield e
    e.close()


async def started(e, agent="A-05"):
    tid = e.task()
    r = await e.mgr.start_run("demo", agent, tid)
    await e.until(lambda: e.agent(agent)["status"] == "running", what="the run is up")
    await e.settle()
    return tid, e.mgr.live[("demo", r["id"])]


async def event(e, live, kind, **data):
    await e.mgr._on_event_safe(live, WorkerEvent(live.run_id, 99, "2026-01-01T00:00:00+00:00", kind, data))


async def cleanup(e):
    await e.mgr.stop_all()
    await e.until(lambda: not e.mgr.live, what="the runs end")


def card(e):
    return next(a for a in project_detail(e.conn, "demo", e.mgr.data_dir, e.mgr)["agents"] if a["id"] == "A-05")


def shown(e):
    """(state, note) of the run, the same in the list and on its page, and the card's (status, note)."""
    item = next(r for r in list_runs_data(e.mgr, "demo")["items"] if r["id"] == "A-05.1")
    one = e.mgr.get_run("demo", "A-05.1")
    assert (one["state"], one["silent"]) == (item["state"], item["silent"])
    agent = card(e)
    return (item["state"], item["silent"]), (agent["status"], agent.get("silent"))


def test_a_silent_run_says_since_when_and_stays_running(env):
    e = env

    async def go():
        _, live = await started(e)
        e.now += 14 * 60
        early = shown(e)
        e.now += 2 * 60
        late = shown(e)
        await event(e, live, "assistant_text", text="back")
        again = shown(e)
        await cleanup(e)
        return early, late, again

    early, late, again = run(go())
    assert early == again == (("running", None), ("running", None))
    (state, note), (status, on_card) = late
    assert (state, status) == ("running", "running")
    assert note == on_card and note.startswith("no sign of life since ")


HOLDS = {  # what makes a run wait or end: nothing is expected from it
    "paused": ("paused", True), "gate": ("waiting", 1), "question": ("asks", {"q": None}), "po": ("po_wait", {"P-1"}),
    "turn over": ("turn_active", False), "done": ("done", True), "ending": ("ending", True),
    "exit reason": ("exit_reason", "stopped"), "usage limit": None}


@pytest.mark.parametrize("wait", list(HOLDS))
def test_a_run_that_waits_is_not_silent(env, wait):
    e = env

    async def go():
        _, live = await started(e)
        if HOLDS[wait]:
            name, value = HOLDS[wait]
            before = getattr(live, name)
            setattr(live, name, value)
        else:
            e.mgr.seats.setdefault(live.seat_key, {"windows": {}})["paused_until"] = e.now + 10 ** 6
        e.now += 500 * 60
        note = e.mgr.silent_note(live)
        if HOLDS[wait]:
            setattr(live, name, before)
        await cleanup(e)
        return note

    assert run(go()) is None


def test_an_open_tool_call_counts_only_after_two_hours_and_half_an_hour_of_quiet(env):
    e = env

    async def go():
        _, live = await started(e)
        await event(e, live, "tool_call", id="t1", name="mcp__docs__search", input={})
        e.now += 110 * 60
        young = e.mgr.silent_note(live)
        await event(e, live, "assistant_text", text="a subagent still talks")
        e.now += 20 * 60  # the call is 130 minutes old, the last event 20
        talking = e.mgr.silent_note(live)
        e.now += 11 * 60
        quiet = e.mgr.silent_note(live)
        await cleanup(e)
        return young, talking, quiet

    young, talking, quiet = run(go())
    assert young is None and talking is None and "(open call: mcp__docs__search)" in quiet


@pytest.mark.parametrize("closed_by", ["tool_result", "turn_end"])
def test_a_call_that_is_over_no_longer_holds_the_clock(env, closed_by):
    e = env

    async def go():
        _, live = await started(e)
        await event(e, live, "tool_call", id="t1", name="Bash", input={})
        await event(e, live, closed_by, **({"id": "t1", "ok": True} if closed_by == "tool_result" else {"is_error": True}))
        live.turn_active = True  # after a turn end: the next turn
        e.now += 16 * 60
        note = e.mgr.silent_note(live)
        await cleanup(e)
        return note

    note = run(go())
    assert note and "Bash" not in note


def test_the_clock_and_the_open_call_start_new_after_an_approval(env):
    e = env

    async def go():
        _, live = await started(e)
        await event(e, live, "tool_call", id="t1", name="Bash", input={})
        e.gate.hold = asyncio.Event()
        asked = asyncio.create_task(e.mgr._ask_gate(live, "risky", {}))
        await e.until(lambda: live.waiting == 1, what="the gate is open")
        e.now += 5 * 3600
        e.gate.hold.set()
        await asked
        e.now += 31 * 60  # the call is 5.5 hours old, but only the 31 minutes since the answer count
        note = e.mgr.silent_note(live)
        await cleanup(e)
        return note

    assert run(go()) is None


def test_a_message_sent_to_the_run_starts_the_clock_new(env):
    e = env

    async def go():
        _, live = await started(e)
        e.now += 3600
        real, sent = e.mgr.adapter.send, []

        async def send(handle, text):  # the fake worker is mid-turn and takes no second one
            sent.append(text)

        e.mgr.adapter.send = send
        await e.mgr._send(live, "go on")
        e.mgr.adapter.send = real
        note = e.mgr.silent_note(live)
        await cleanup(e)
        return note

    assert run(go()) is None


def test_the_clock_starts_new_when_a_usage_limit_is_over(env):
    e = env

    async def no_wait(seconds):
        return None

    async def go():
        _, live = await started(e)
        e.mgr._sleep = no_wait
        live.paused = True
        e.mgr.seats[live.seat_key] = {"windows": {}, "paused_until": e.now, "fails": 1}
        e.now += 3600
        await e.mgr._resume_seat(live.seat_key)
        note = e.mgr.silent_note(live)
        await cleanup(e)
        return note

    assert run(go()) is None


def test_a_run_that_only_just_began_to_start_is_not_silent(env):
    e = env
    tid = e.task()
    up = asyncio.Event()

    async def never(spec):
        up.set()
        await asyncio.Event().wait()

    e.mgr.adapter.start = never

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the start is under way")
        e.now += 60
        early = e.mgr.silent_runs("demo")
        e.now += 16 * 60
        late = e.mgr.silent_runs("demo")
        e.mgr.live[KEY].driver.cancel()
        await asyncio.wait([starter])
        return early, late

    early, late = run(go())
    assert early == {} and list(late) == ["A-05.1"]


def test_a_silent_run_is_noted_only_in_its_own_project(env):
    e = env

    async def go():
        await started(e)
        e.now += 16 * 60
        seen = list(e.mgr.silent_runs("demo")), e.mgr.silent_runs("demo2")
        await cleanup(e)
        return seen

    assert run(go()) == (["A-05.1"], {})
