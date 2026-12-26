"""A live run with a turn on that sends no worker event for 15 minutes says "no sign of life since hh:mm" on its
card, in the runs list and on its page. It stays a running run. After 30 minutes moshpit stops it, marks its task
stuck and tells the lead. A run that waits for a person or for its usage limit is left alone."""

import asyncio
import contextlib
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app, project_detail
from moshpit.runs import manager
from moshpit.runs.routes import list_runs_data
from moshpit.workers.base import WorkerEvent
from tests.fakes import FakeClient
from tests.run_env import Env
from tests.test_runs import hang_behavior, run

KEY = ("demo", "A-05.1")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.sdk.behavior = hang_behavior()
    yield e
    e.close()


class Flow:
    """The part of the flow a run end reaches: what the lead is told."""

    def __init__(self):
        self.told, self.failed = [], []

    def on_run_failed(self, pid, agent_id, run_id, reason):
        self.failed.append(reason)

    def _later(self, fn, *args):
        fn(*args)

    def run_silent(self, pid, tid, reason):
        self.told.append((tid, reason))


async def started(e, agent="A-05"):
    tid = e.task()
    r = await e.mgr.start_run("demo", agent, tid)
    await e.until(lambda: e.agent(agent)["status"] == "running", what="the run is up")
    await e.settle()
    return tid, e.mgr.live[("demo", r["id"])]


async def event(e, live, kind, **data):
    await e.mgr._on_event_safe(live, WorkerEvent(live.run_id, 99, "2026-01-01T00:00:00+00:00", kind, data))


async def check(e, minutes):
    e.now += minutes * 60
    await e.mgr.end_silent()
    await e.settle()


async def ended(e, *keys):
    await e.until(lambda: not set(keys) & set(e.mgr.live) and not e.mgr._finishing, what="the run ends")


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


def test_a_run_silent_for_30_minutes_is_stopped_and_the_lead_told_once(env):
    e = env

    async def go():
        tid, _ = await started(e)
        e.mgr.flow = flow = Flow()
        await check(e, 29)
        assert KEY in e.mgr.live
        await check(e, 2)
        await ended(e, KEY)
        await check(e, 30)
        return tid, flow

    tid, flow = run(go())
    row, agent = e.run("A-05.1"), e.agent("A-05")
    assert (row["status"], row["exit_reason"]) == ("failed", "silent")
    assert agent["status"] == "failed" and "no sign of life since" in agent["step"]
    assert e.q("SELECT status FROM task WHERE project_id='demo' AND id=?", tid)[0]["status"] == "stuck"
    assert [t for t, _ in flow.told] == [tid] and "no sign of life since" in flow.told[0][1]
    assert flow.failed == ["the run showed no sign of life"]  # what a failed try says


def test_a_persons_stop_is_not_reported_as_silent(env):
    e = env

    async def go():
        tid, live = await started(e)
        e.mgr.flow = flow = Flow()
        e.now += 3600
        await e.mgr.stop("demo", "A-05.1")
        await check(e, 0)
        await ended(e, KEY)
        return flow

    flow = run(go())
    assert e.run("A-05.1")["exit_reason"] == "stopped" and flow.told == []


def test_an_error_on_one_run_does_not_keep_the_others_running(env):
    e = env

    async def go():
        _, first = await started(e, "A-05")
        _, second = await started(e, "A-06")
        real = e.mgr._silent_for

        def broken(live):
            if live is first:
                raise RuntimeError("boom")
            return real(live)

        e.mgr._silent_for = broken
        await check(e, 31)
        await ended(e, ("demo", "A-06.1"))
        left = KEY in e.mgr.live
        e.mgr._silent_for = real
        await cleanup(e)
        return left

    assert run(go())
    assert e.run("A-06.1")["exit_reason"] == "silent"


def test_a_start_that_never_returns_is_ended(env):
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
        await check(e, 31)
        with contextlib.suppress(Exception):
            await starter
        await ended(e, KEY)

    run(go())
    assert (e.run("A-05.1")["status"], e.run("A-05.1")["exit_reason"]) == ("failed", "silent")
    assert e.q("SELECT status FROM task WHERE project_id='demo' AND id=?", tid)[0]["status"] == "stuck"


def test_a_cancel_that_is_not_from_the_watch_stays_a_cancel(env):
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
        driver = e.mgr.live[KEY].driver
        driver.cancel()  # as a server that shuts down does
        await asyncio.wait({driver})
        starter.cancel()
        await asyncio.wait({starter})
        return driver.cancelled()

    assert run(go())


def test_the_watch_loop_checks_again_and_again(env, monkeypatch):
    e = env
    calls = []

    async def fake():
        calls.append(1)

    monkeypatch.setattr(e.mgr, "end_silent", fake)

    async def go():
        t = asyncio.create_task(e.mgr.watch_silent(every_s=0))
        await e.until(lambda: len(calls) > 2, what="the loop checks")
        t.cancel()

    run(go())


async def watched(e, gaps):
    """The server's own loop: `gaps` are the seconds that pass before each of its checks."""
    done, left = asyncio.Event(), list(gaps)
    real = e.mgr._sleep

    async def sleep(seconds):
        if not left:
            done.set()
            await asyncio.Event().wait()
        e.now += left.pop(0)

    e.mgr._sleep = sleep
    loop = asyncio.create_task(e.mgr.watch_silent())
    await done.wait()
    loop.cancel()
    e.mgr._sleep = real
    await e.settle()


ASLEEP = 40 * 60  # the computer slept: the server did not run either


def test_time_in_which_the_server_did_not_run_does_not_count(env):
    e = env
    flow = Flow()

    async def go():
        tid, live = await started(e)
        e.mgr.flow = flow
        await watched(e, [ASLEEP, 60])
        after = (e.run("A-05.1")["status"], live.exit_reason, list(flow.told), shown(e)[0])
        await watched(e, [60] * 31)  # and then it really is quiet
        await ended(e, KEY)
        return tid, after

    tid, after = run(go())
    assert after == ("running", None, [], ("running", None))
    assert e.run("A-05.1")["exit_reason"] == "silent" and [t for t, _ in flow.told] == [tid]


def test_an_open_tool_call_starts_new_after_the_server_did_not_run(env):
    e = env

    async def go():
        _, live = await started(e)
        await event(e, live, "tool_call", id="c1", name="Bash", input={})
        await watched(e, [3 * 3600] + [60] * 31)  # without a new start the call would be 3 hours old
        reason = live.exit_reason
        await cleanup(e)
        return reason

    assert run(go()) is None


def test_a_start_under_way_starts_new_after_the_server_did_not_run(env):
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
        await watched(e, [ASLEEP, 60])
        reason = e.mgr.live[KEY].exit_reason
        await watched(e, [60] * 31)
        with contextlib.suppress(Exception):
            await starter
        await ended(e, KEY)
        return reason

    assert run(go()) is None
    assert e.run("A-05.1")["exit_reason"] == "silent"


def test_a_hung_connect_leaves_no_cli_behind(env, monkeypatch):
    e = env
    tid = e.task()

    async def hang(client):
        client.connected = True
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeClient, "connect", hang)

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(lambda: e.sdk.clients and e.client().connected, what="the CLI is being connected")
        await check(e, 31)
        with contextlib.suppress(Exception):
            await starter
        await ended(e, KEY)

    run(go())
    assert e.client().disconnected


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


def test_a_driver_that_fails_while_it_is_closed_still_ends_as_silent(env):
    e = env
    tid = e.task()
    up = asyncio.Event()

    async def breaks(spec):
        up.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("broke while closing") from None

    e.mgr.adapter.start = breaks

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the start is under way")
        await check(e, 31)
        with contextlib.suppress(Exception):
            await starter
        await ended(e, KEY)

    run(go())
    assert e.run("A-05.1")["exit_reason"] == "silent"


@pytest.mark.parametrize("case", ["a reviewer", "a task that moved on"])
def test_no_task_is_marked_stuck_and_nobody_told_for(env, case):
    e = env

    async def go():
        tid, live = await started(e)
        e.mgr.flow = flow = Flow()
        if case == "a reviewer":
            live.role_id = "reviewer"
        else:
            e.conn.execute("UPDATE task SET status = 'review' WHERE project_id = 'demo' AND id = ?", (tid,))
            e.conn.commit()
        await check(e, 31)
        await ended(e, KEY)
        await asyncio.wait({live.driver})
        return tid, flow, live.driver

    tid, flow, ran = run(go())
    assert e.run("A-05.1")["exit_reason"] == "silent" and flow.told == []
    assert ran.done() and ran.exception() is None  # the run's end went through to its last step
    assert e.q("SELECT status FROM task WHERE project_id='demo' AND id=?", tid)[0]["status"] != "stuck"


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


def never_starts(e, up):
    async def never(spec):
        up.set()
        await asyncio.Event().wait()

    e.mgr.adapter.start = never


@pytest.mark.parametrize("how", ["stop", "kill"])
def test_a_hung_start_that_a_person_stopped_is_ended(env, how):
    e = env
    tid = e.task()
    up = asyncio.Event()
    never_starts(e, up)

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the start is under way")
        e.mgr.flow = flow = Flow()  # after the take-over, which this stand-in does not do
        await (e.mgr.stop("demo", "A-05.1") if how == "stop" else e.mgr.kill_all())
        finish, slow = e.mgr._finish, asyncio.Event()

        async def slow_finish(live):
            await slow.wait()
            await finish(live)

        e.mgr._finish = slow_finish
        await check(e, 31)
        await check(e, 1)  # a second look does not cancel the end that is under way
        slow.set()
        await ended(e, KEY)
        await asyncio.wait([starter])
        return flow

    flow = run(go())
    row = e.run("A-05.1")
    assert (row["status"], row["exit_reason"]) == ("interrupted", "stopped") and flow.told == []
    assert e.mgr._launching == 0
    task = e.q("SELECT status, agent_id FROM task WHERE id = ?", tid)[0]
    assert (task["status"], task["agent_id"]) == (("ready", None) if how == "stop" else ("stuck", "A-05"))


def test_the_queue_moves_after_a_hung_start_is_ended(env):
    e = env
    one, two = e.task("one"), e.task("two")
    e.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
    e.conn.commit()
    up = asyncio.Event()
    real = e.mgr.adapter.start

    async def first_hangs(spec):
        if spec.run_id == "A-05.1":
            up.set()
            await asyncio.Event().wait()
        return await real(spec)

    e.mgr.adapter.start = first_hangs

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", one))
        await e.until(up.is_set, what="the start is under way")
        assert (await e.mgr.start_run("demo", "A-06", two))["state"] == "queued"
        await check(e, 31)
        await asyncio.wait([starter])
        await e.until(lambda: ("demo", "A-06.1") in e.mgr.live, what="the waiting run starts")
        await cleanup(e)

    run(go())


@pytest.mark.parametrize("stopped", [False, True], ids=["left alone", "stopped meanwhile"])
def test_a_seat_check_that_never_answers_is_given_up(env, monkeypatch, stopped):
    e = env
    tid = e.task()
    up = asyncio.Event()
    monkeypatch.setattr(manager, "SEAT_CHECK_S", 0.05)

    async def never(seat):
        up.set()
        await asyncio.Event().wait()

    e.mgr.auth_check, e.mgr.adapter.check = True, never

    async def go():
        starter = asyncio.create_task(e.mgr.start_run("demo", "A-05", tid))
        await e.until(up.is_set, what="the seat is being checked")
        if stopped:
            await e.mgr.stop("demo", "A-05.1")
        await asyncio.wait([starter])
        return starter.exception()

    error = run(go())
    assert e.mgr._launching == 0 and not e.mgr._starting
    if stopped:
        assert error.code == "START_STOPPED" and not e.q("SELECT 1 FROM run WHERE project_id='demo'")
    else:
        row = e.run("A-05.1")
        assert row["status"] == "failed" and "gave no answer" in e.agent("A-05")["step"]


def test_the_server_runs_the_silent_check(env, monkeypatch):
    started_watch = []

    async def watch(self, every_s=60.0):
        started_watch.append(self)

    monkeypatch.setattr(manager.RunManager, "watch_silent", watch)
    app = create_app(env.db_path)
    with TestClient(app):
        pass
    assert started_watch == [app.state.runs]


def test_the_watch_records_the_time_in_which_the_server_did_not_run(env):
    e = env
    before = e.now
    run(watched(e, [60, ASLEEP]))
    rows = [(datetime.fromisoformat(r["started"]).timestamp(), datetime.fromisoformat(r["ended"]).timestamp())
            for r in e.q("SELECT started, ended FROM server_gap")]
    assert rows == [(before + 60, before + 60 + ASLEEP)]


def test_a_gap_that_cannot_be_stored_leaves_the_watch_running(env, monkeypatch):
    e = env
    checks = []

    async def end_silent():
        checks.append(1)

    def broken(since, until):
        raise OSError("disk full")

    monkeypatch.setattr(e.mgr, "_record_gap", broken)
    monkeypatch.setattr(e.mgr, "end_silent", end_silent)

    async def go():
        t = asyncio.create_task(watched(e, [ASLEEP, 60]))
        done, _ = await asyncio.wait([t], timeout=20)
        t.cancel()
        assert done and len(checks) == 2

    run(go())
