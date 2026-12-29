"""New runs wait while the disk is nearly full: every start passes the disk gate, the wait is said on the bus once
per state change, and queued runs start by themselves when space comes back. The disk is a fake: no test fills a
real one."""

import asyncio
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from tests.run_env import Env
from tests.test_runs import finish_behavior, hang_behavior, run

GIB = 1024 ** 3


class FakeDisk:
    """The free space on the data disk: a number of GiB the test moves, or None for a reading that fails.
    `fail_from` is the 1-based call number from which every reading raises OSError, until the test clears it:
    a run of failed readings, wherever in the flow they land and whatever the free space says."""

    def __init__(self, free_gib: float | None = 100.0):
        self.free_gib = free_gib
        self.calls = 0
        self.paths: list = []
        self.fail_from: int | None = None

    def __call__(self, path):
        self.calls += 1
        self.paths.append(path)
        if self.free_gib is None or (self.fail_from is not None and self.calls >= self.fail_from):
            raise OSError("free space unreadable")
        return int(self.free_gib * GIB)


def make_env(tmp_path, repo, monkeypatch, min_free="20", free_gib=100.0):
    """A RunManager over a fake disk; MOSHPIT_MIN_FREE_GB is set before the manager reads it."""
    if min_free is None:
        monkeypatch.delenv("MOSHPIT_MIN_FREE_GB", raising=False)
    else:
        monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", min_free)
    disk = FakeDisk(free_gib)
    return Env(tmp_path, repo, monkeypatch, disk_free=disk), disk


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def disk_events(out):
    return [ev for ev in out if ev.get("kind") == "disk"]


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    pair = make_env(tmp_path, repo, monkeypatch)
    yield pair
    pair[0].close()


# the floor: what MOSHPIT_MIN_FREE_GB means ------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, 20 * GIB),          # unset: the default floor is 20 GiB
    ("20", 20 * GIB),
    ("0", 0),                  # 0 turns the check off
    ("-5", 20 * GIB),          # negative: not a number of GiB, so the default
    ("abc", 20 * GIB),         # garbage: the default
    ("nan", 20 * GIB),         # not a number: the default, it would crash the int() below
    ("inf", 20 * GIB),         # not a size: the default
    ("2.5", int(2.5 * GIB)),   # a fraction of a GiB is fine
])
def test_min_free_gb_env_is_parsed_like_the_other_limits(tmp_path, repo, monkeypatch, value, expected):
    e, _ = make_env(tmp_path, repo, monkeypatch, min_free=value)
    assert e.mgr.min_free_bytes == expected
    e.close()


# ok -> low: the start waits, the change is said on the bus once (the event feeds a future global stream; the human sees the disk in the overview) -------

def test_low_disk_queues_the_start_and_publishes_one_low_event(env):
    e, disk = env
    e.sdk.behavior = finish_behavior()
    tid = e.task()
    disk.free_gib = 5  # under the 20 GiB floor

    async def go():
        q = e.bus.subscribe()
        r = await e.mgr.start_run("demo", "A-05", tid)
        await e.settle()
        return r, drain(q)

    r, out = run(go())
    assert r["state"] == "queued"
    assert not e.mgr.live and not e.sdk.clients  # nothing launched
    assert e.agent("A-05")["status"] == "starting" and e.agent("A-05")["step"] == "queued"
    events = disk_events(out)
    assert len(events) == 1
    ev = events[0]
    assert (ev["project_id"], ev["run_id"], ev["level"]) == (None, None, "low")
    assert ev["free_bytes"] == 5 * GIB and ev["min_free_bytes"] == 20 * GIB
    assert isinstance(ev["at"], str) and ev["at"]  # like the seat notices: db.now()
    assert disk.paths and all(p == e.mgr.data_dir for p in disk.paths)  # the data disk is the one checked


def test_low_reason_names_the_floor_and_holds_no_path(env):
    e, disk = env
    disk.free_gib = 12
    why = e.mgr.disk_block()
    assert why is not None and "disk space low" in why
    assert "12 GiB free" in why and "20 GiB" in why and "MOSHPIT_MIN_FREE_GB=0" in why
    assert "/" not in why and str(e.mgr.data_dir) not in why  # no path in the text


# low -> low: further starts queue, nothing is repeated ----------------------------------------------------------------

def test_two_starts_while_low_queue_with_one_event_and_one_timer(env):
    e, disk = env
    disk.free_gib = 5
    tid1, tid2 = e.task("first"), e.task("second")

    async def go():
        q = e.bus.subscribe()
        r1 = await e.mgr.start_run("demo", "A-05", tid1)
        timer = e.mgr._timers.get("disk")
        r2 = await e.mgr.start_run("demo", "A-06", tid2)
        await e.settle()
        # the timer facts are taken while the loop runs: after it, asyncio cancels the pending recheck task
        one_timer = timer is not None and not timer.done() and e.mgr._timers.get("disk") is timer
        return r1, r2, one_timer, drain(q)

    r1, r2, one_timer, out = run(go())
    assert r1["state"] == "queued" and r2["state"] == "queued"
    assert e.agent("A-05")["step"] == "queued" and e.agent("A-06")["step"] == "queued"
    assert len(disk_events(out)) == 1  # the state stayed low: the change is said once, not per start
    assert one_timer  # the second start kept the one timer; it spawned no second
    assert 60.0 in e.sleeps  # the recheck loop waits 60 s between looks at the disk


# low -> ok: the timer's drain launches the queued runs, the change is said on the bus once ---------------------------------------------------------

def test_space_back_drains_the_queue_and_publishes_ok(env):
    e, disk = env
    e.sdk.behavior = finish_behavior()
    disk.free_gib = 5
    tid = e.task()

    async def go():
        q = e.bus.subscribe()
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        timer = e.mgr._timers["disk"]
        disk.free_gib = 100  # space comes back; nobody calls the manager, the timer finds it
        await e.until(lambda: not e.mgr.queue and not e.mgr.live and not e.mgr._launching, what="drained")
        await e.until(lambda: e.run(r["id"])["status"] == "finished", what="finished")
        return timer, drain(q)

    timer, out = run(go())
    levels = [ev["level"] for ev in disk_events(out)]
    assert levels == ["low", "ok"]  # one of each, in order; none repeated while the state holds
    assert timer.done() and "disk" not in e.mgr._timers  # the recheck timer stopped


def test_the_disk_timer_stops_when_space_is_back_even_if_the_seat_blocks(env):
    e, disk = env
    disk.free_gib = 5
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        seat_key = e.mgr.queue[0].seat_key
        disk.free_gib = 100  # space comes back
        e.mgr.seats[seat_key] = {"windows": {}, "paused_until": e.now + 9999}  # but the seat is paused
        await e.settle()
        return r

    run(go())
    assert "disk" not in e.mgr._timers  # the disk is ok: the disk timer stopped, the seat rule owns the wait now
    assert e.mgr.queue and not e.mgr.live  # the run still waits, on the seat, not the disk


def test_the_disk_timer_stops_when_the_queue_empties_while_the_disk_stays_low(env):
    e, disk = env
    disk.free_gib = 5
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        await e.mgr.kill_all()  # the queued run is dropped; the disk stays low
        await e.settle()
        return r

    run(go())
    assert not e.mgr.queue
    assert "disk" not in e.mgr._timers  # nothing waits anymore: the recheck timer stopped


def test_failed_readings_inside_the_recheck_loop_keep_the_timer_alive(env):
    """The loop stops only on a reading that succeeded and is at or above the floor: failed readings while the
    disk is low must not end the timer, or the queued run would wait forever. Every reading from the loop's first
    drain on fails, so the failures land in the drain or in the loop's own check, whatever readings the flow adds;
    the seat is paused, so no failed reading in the drain can launch the run and the only thing that can end the
    timer is its own stop condition. Then the test clears the failures and the pause: the next drain launches the
    run by itself, with no new start_run call."""
    e, disk = env
    e.sdk.behavior = finish_behavior()
    disk.free_gib = 5  # under the 20 GiB floor
    disk.fail_from = 2  # the start's own gate (1) reads low; every reading from the loop's drain on fails
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        seat_key = e.mgr.queue[0].seat_key
        e.mgr.seats[seat_key] = {"windows": {}, "paused_until": e.now + 9999}  # the paused seat holds the run back
        await e.until(lambda: disk.calls >= 4, what="the loop outlives failed readings")  # the old stop ends it at 3
        disk.fail_from = None  # the readings succeed again, and say the disk is ok
        disk.free_gib = 100  # space comes back; nobody calls the manager, the timer finds it
        e.mgr.seats[seat_key]["paused_until"] = 0  # the seat is free: the next drain launches the run

        def status():  # the run row appears only when the run launches
            rows = e.q("SELECT status FROM run WHERE project_id='demo' AND id=?", r["id"])
            return rows[0]["status"] if rows else "not launched"

        await e.until(lambda: status() == "finished", what="the run starts by itself")
        return r

    r = run(go())
    assert e.run(r["id"])["status"] == "finished"  # the timer outlived the failed readings


# a run that is already live keeps running ----------------------------------------------------------------

def test_a_live_run_keeps_running_when_the_disk_goes_low(env):
    e, disk = env
    e.sdk.behavior = hang_behavior()
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.run(r["id"])["status"] == "running", what="running")
        disk.free_gib = 5  # the disk fills while the run is live
        await e.settle()
        queued = await e.mgr.start_run("demo", "A-06", e.task("next"))
        await e.settle()
        # the facts are taken while the loop runs: after it, the run task is cancelled and the row ends
        return r, queued, e.run(r["id"])["status"], ("demo", r["id"]) in e.mgr.live

    r, queued, status, live = run(go())
    assert status == "running" and live  # the live run is not stopped or interrupted
    assert queued["state"] == "queued"  # only new starts wait


def test_a_cancelled_run_starts_nothing_and_makes_no_new_disk_timer(env):
    """A loop that closes cancels its tasks. The end of a cancelled run must not make a new recheck timer: nothing
    cancels it, and asyncio logs it as destroyed in whatever runs later."""
    e, disk = env
    e.sdk.behavior = hang_behavior()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", e.task())
        await e.until(lambda: e.run(r["id"])["status"] == "running", what="running")
        disk.free_gib = 5
        queued = await e.mgr.start_run("demo", "A-06", e.task("next"))
        timer, driver = e.mgr._timers["disk"], e.mgr.live[("demo", r["id"])].driver
        for task in (timer, driver):  # as at the end of asyncio.run, the timer done first: the order that leaked
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return queued, e.mgr._timers.get("disk") is timer, [x.run_id for x in e.mgr.queue]

    queued, same_timer, waiting = run(go())
    assert same_timer
    assert waiting == [queued["id"]]


# the gate answers first: no seat poll while the disk is low ----------------------------------------------------------------

def test_no_seat_poll_starts_while_the_disk_is_low(env):
    e, disk = env
    disk.free_gib = 5
    e.mgr.poll_on_start = True  # metering on: a stale seat would normally trigger a poll
    polls = []

    async def usage(seat):
        polls.append(seat)
        return None

    e.mgr.adapter.usage = usage
    r = run(e.mgr.start_run("demo", "A-05", e.task()))
    assert r["state"] == "queued"
    assert polls == []  # the disk gate answers first: no seat is polled while the run waits on the disk
    assert not any(k.startswith("poll:") or k.startswith("retry:") for k in e.mgr._timers)


# the check off and a failed reading: the guard never gets in the way ----------------------------------------------------------------

def test_check_off_never_blocks_and_never_reads_the_disk(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", "0")
    disk = FakeDisk(0.0)  # the disk looks full
    e = Env(tmp_path, repo, monkeypatch, disk_free=disk)
    e.sdk.behavior = finish_behavior()
    tid = e.task()

    async def go():
        q = e.bus.subscribe()
        r = await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.run(r["id"])["status"] == "finished", what="finished")
        return r, drain(q)

    try:
        r, out = run(go())
        assert r["state"] != "queued"  # a full-looking disk does not queue with the check off
        assert e.run(r["id"])["status"] == "finished"
        assert not disk_events(out) and disk.calls == 0  # the check is off: the disk is never read, nothing is said
        assert "disk" not in e.mgr._timers
    finally:
        e.close()


def test_the_conftest_fixture_keeps_the_guard_off_for_tests_that_do_not_set_it(tmp_path, repo, monkeypatch):
    """No setenv here: the autouse fixture in conftest sets MOSHPIT_MIN_FREE_GB=0, so the guard is off for every
    test that does not ask for it and no unrelated start-path test depends on how full the host disk is."""
    disk = FakeDisk(0.0)  # a disk that looks full: with the fixture in force it is never even read
    e = Env(tmp_path, repo, monkeypatch, disk_free=disk)
    e.sdk.behavior = finish_behavior()
    tid = e.task()

    async def go():
        r = await e.mgr.start_run("demo", "A-05", tid)
        await e.until(lambda: e.run(r["id"])["status"] == "finished", what="finished")
        return r

    try:
        assert e.mgr.min_free_bytes == 0  # the fixture is in force
        r = run(go())
        assert r["state"] != "queued" and disk.calls == 0  # the run starts and the disk is never read
    finally:
        e.close()


def test_a_failing_reading_never_blocks_and_is_logged_once(env, caplog):
    e, disk = env
    disk.free_gib = None  # every reading fails
    e.sdk.behavior = finish_behavior()

    async def go():
        q = e.bus.subscribe()
        r1 = await e.mgr.start_run("demo", "A-05", e.task("first"))
        await e.until(lambda: e.run(r1["id"])["status"] == "finished", what="first finished")
        r2 = await e.mgr.start_run("demo", "A-06", e.task("second"))
        await e.until(lambda: e.run(r2["id"])["status"] == "finished", what="second finished")
        return drain(q)

    with caplog.at_level(logging.WARNING):
        out = run(go())
    assert not disk_events(out)  # a failed reading neither blocks a start nor says the disk is low
    # the manager's records only: other loggers can name it, for example asyncio about a task of an earlier test
    warned = [r for r in caplog.records if r.name == "moshpit.runs" and "disk" in r.getMessage()]
    assert len(warned) == 1  # logged once per run of failing readings, not once per start


def test_a_good_reading_ends_the_run_of_errors_so_the_next_failure_is_said_again(env, caplog):
    """fail -> ok -> fail: the good reading ends the run of errors, so the next failing reading is a new run and
    its warning is logged again. Without the reset the first failure would silence every later one for ever."""
    e, disk = env
    with caplog.at_level(logging.WARNING):
        disk.free_gib = None
        assert e.mgr.disk_block() is None  # the first failing reading: never blocks
        disk.free_gib = 100
        assert e.mgr.disk_block() is None  # the good reading ends the run of errors
        disk.free_gib = None
        assert e.mgr.disk_block() is None  # a new run of errors: said again
    warned = [r for r in caplog.records if "disk" in r.getMessage()]
    assert len(warned) == 2  # once per run of errors, not once for ever


# the state is shown: disk_status and the overview ----------------------------------------------------------------

def test_disk_status_reports_the_free_space_the_floor_and_low(env):
    e, disk = env
    assert e.mgr.disk_status() == {"free_bytes": 100 * GIB, "min_free_bytes": 20 * GIB, "low": False}
    disk.free_gib = 5
    assert e.mgr.disk_status() == {"free_bytes": 5 * GIB, "min_free_bytes": 20 * GIB, "low": True}


def test_disk_status_with_the_check_off_and_a_failing_reading(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", "0")
    disk = FakeDisk(0.0)
    e = Env(tmp_path, repo, monkeypatch, disk_free=disk)
    try:
        assert e.mgr.disk_status() == {"free_bytes": None, "min_free_bytes": 0, "low": False}
        assert disk.calls == 0  # the check is off: nothing is read
        e.mgr.min_free_bytes = 20 * GIB  # the check back on
        assert e.mgr.disk_status() == {"free_bytes": 0, "min_free_bytes": 20 * GIB, "low": True}
        disk.free_gib = None  # the reading fails: the status says nothing, it does not claim low
        assert e.mgr.disk_status() == {"free_bytes": None, "min_free_bytes": 20 * GIB, "low": False}
    finally:
        e.close()


def test_overview_shows_the_disk_state(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", "20")
    app = create_app(tmp_path / "db" / "m.db")
    app.state.runs.disk_free = lambda p: 5 * GIB
    with TestClient(app) as c:
        assert c.get("/v1/overview").json()["disk"] == {"free_bytes": 5 * GIB, "min_free_bytes": 20 * GIB,
                                                        "low": True}
        app.state.runs.disk_free = lambda p: 100 * GIB
        assert c.get("/v1/overview").json()["disk"]["low"] is False


def test_disk_status_says_the_ok_event_when_space_comes_back_after_the_queue_emptied(env):
    """The queue empties while the disk is low and the recheck timer stops with it; when space comes back nobody
    is left to say the change, so the overview's look reconciles: disk_status() publishes one "ok" event, and a
    second call publishes none."""
    e, disk = env
    disk.free_gib = 5
    tid = e.task()

    async def go():
        q = e.bus.subscribe()
        r = await e.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "queued"
        await e.settle()  # the bus delivers through call_soon: give the event a turn to arrive
        started = disk_events(drain(q))  # the start said the disk is low
        await e.mgr.kill_all()  # the queue empties while the disk stays low; the timer stops with it
        await e.settle()
        assert not e.mgr.queue
        disk.free_gib = 100  # space comes back; only the overview looks now
        first = e.mgr.disk_status()
        await e.settle()
        after_first = drain(q)
        second = e.mgr.disk_status()
        await e.settle()
        after_second = drain(q)
        return started, first, second, after_first, after_second

    started, first, second, after_first, after_second = run(go())
    assert [ev["level"] for ev in started] == ["low"]  # the queue filled while the disk was low
    assert first == {"free_bytes": 100 * GIB, "min_free_bytes": 20 * GIB, "low": False}
    assert second == first
    assert [ev["level"] for ev in disk_events(after_first)] == ["ok"]  # the look says the change once
    assert disk_events(after_second) == []  # the state holds: nothing is repeated


# one change of state, two looks at once: it is said once --------------------------------------------------------------------

def test_two_concurrent_looks_at_one_change_of_state_say_it_once(env):
    """The overview route reconciles the disk on a worker thread while the start paths and the recheck loop
    reconcile it on the event loop: two looks at the same change of state must say it once, not once per look.
    The stub holds both looks until both have read the disk, so the change from low to ok is open to both at
    the same time; exactly one event is said and both looks agree on the state."""
    e, disk = env
    disk.free_gib = 5  # under the 20 GiB floor: the state starts low, and is said
    gate = threading.Barrier(2, timeout=10)

    async def go():
        q = e.bus.subscribe()
        e.mgr.disk_status()  # the low state is established and said once
        await e.settle()  # the bus delivers through call_soon: give the event a turn to arrive
        assert [ev["level"] for ev in disk_events(drain(q))] == ["low"]
        disk.free_gib = 100  # space comes back; the change is open to both looks
        real_free = e.mgr.disk_free

        def both_have_read(path):
            free = real_free(path)
            gate.wait()  # both callers have read the disk; neither has reconciled yet.
            # A broken barrier means the overlap never happened and the test proves nothing: the error
            # must surface, it is not swallowed
            return free

        e.mgr.disk_free = both_have_read
        results: list = []
        errors: list = []

        def look():
            try:
                results.append(e.mgr.disk_status())
            except Exception as err:  # noqa: BLE001
                errors.append(err)

        threads = [threading.Thread(target=look) for _ in range(2)]
        for t in threads:
            t.start()
        await e.until(lambda: len(results) + len(errors) == 2, what="both looks finished")
        await e.settle()  # the bus delivers through call_soon: give the events a turn to arrive
        return [r["low"] for r in results], [r["free_bytes"] for r in results], disk_events(drain(q)), errors

    lows, frees, said, errors = run(go())
    assert not errors, errors  # neither look failed
    assert lows == [False, False]  # both looks saw the same recovered state
    assert frees == [100 * GIB, 100 * GIB]
    assert [ev["level"] for ev in said] == ["ok"]  # the change is said once, not once per look