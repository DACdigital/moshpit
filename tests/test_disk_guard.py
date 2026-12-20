"""New runs wait while the disk is nearly full: every start passes the disk gate, the wait is said on the bus once
per state change, and queued runs start by themselves when space comes back. The disk is a fake: no test fills a
real one."""

import logging

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from tests.run_env import Env
from tests.test_runs import finish_behavior, hang_behavior, run

GIB = 1024 ** 3


class FakeDisk:
    """The free space on the data disk: a number of GiB the test moves, or None for a reading that fails."""

    def __init__(self, free_gib: float | None = 100.0):
        self.free_gib = free_gib
        self.calls = 0
        self.paths: list = []

    def __call__(self, path):
        self.calls += 1
        self.paths.append(path)
        if self.free_gib is None:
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
    ("-5", 20 * GIB),          # negative: not a number of GB, so the default
    ("abc", 20 * GIB),         # garbage: the default
    ("nan", 20 * GIB),         # not a number: the default, it would crash the int() below
    ("inf", 20 * GIB),         # not a size: the default
    ("2.5", int(2.5 * GIB)),   # a fraction of a GB is fine
])
def test_min_free_gb_env_is_parsed_like_the_other_limits(tmp_path, repo, monkeypatch, value, expected):
    e, _ = make_env(tmp_path, repo, monkeypatch, min_free=value)
    assert e.mgr.min_free_bytes == expected
    e.close()


# ok -> low: the start waits, the human is told once ---------------------------------------------------------------------------------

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
    assert "12 GB free" in why and "20 GB" in why and "MOSHPIT_MIN_FREE_GB=0" in why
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
    assert len(disk_events(out)) == 1  # the state stayed low: the human is told once
    assert one_timer  # the second start kept the one timer; it spawned no second


# low -> ok: the timer's drain launches the queued runs, the human is told ----------------------------------------------------------------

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
    warned = [r for r in caplog.records if "disk" in r.getMessage()]
    assert len(warned) == 1  # logged once per run of failing readings, not once per start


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