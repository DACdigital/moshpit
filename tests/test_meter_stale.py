"""A seat reading that is too old is unknown: nothing new starts on the seat (L-65)."""

import asyncio

import pytest

from tests.run_env import Env
from tests.test_dispatcher import ready3  # noqa: F401  (fixture)
from tests.test_runs import finish_behavior, run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def good(env, u=0.3):
    return {"five_hour": {"utilization": u, "resets_at": env.now + 3600, "status": "allowed"}}


def metering(env, reply):
    """Turn metering on with a fake usage call; `reply` is a callable returning windows, None or raising."""
    env.mgr.poll_on_start = True
    calls = []

    async def usage(seat):
        calls.append(seat.user_id)
        return reply()

    env.mgr.adapter.usage = usage
    return calls


def test_age_grows_with_the_clock_and_goes_stale(env):
    metering(env, lambda: good(env))
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.reading("default") == {"age_s": 0.0, "stale": False}
    env.now += 600
    assert env.mgr.reading("default") == {"age_s": 600.0, "stale": False}
    env.now += 400
    assert env.mgr.reading("default")["stale"] is True
    m = env.mgr.meter()[0]
    assert m["age_s"] == 1000.0 and m["stale"] and m["stale_after_s"] == 900 and m["polled_at"] == 1_000_000.0


def test_no_reading_is_stale(env):
    assert env.mgr.reading("default") == {"age_s": None, "stale": True}


def test_poll_error_is_recorded_and_cleared(env):
    state = {"mode": "none"}

    def reply():
        if state["mode"] == "boom":
            raise OSError("down")
        return None if state["mode"] == "none" else good(env)

    metering(env, reply)
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.meter()[0]["poll_error"] == "no reading"
    state["mode"] = "boom"
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.meter()[0]["poll_error"] == "OSError" and env.mgr.reading("default")["stale"]
    state["mode"] = "ok"
    run(env.mgr.poll_usage("default", force=True))
    m = env.mgr.meter()[0]
    assert m["poll_error"] is None and not m["stale"]


def test_run_event_refreshes_the_reading(env):
    metering(env, lambda: None)
    env.mgr.seats["default"] = {"windows": {}, "read_at": env.now - 5000}
    assert env.mgr.reading("default")["stale"]
    env.mgr.seats["default"]["read_at"] = env.now  # what _on_rate_limit does with windows
    assert not env.mgr.reading("default")["stale"]


def test_stale_reading_blocks_queue_admit_and_a_fresh_poll_unblocks(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    metering(env, lambda: None)  # polls give nothing: the seat stays unknown

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        assert env.mgr.queued() and not env.mgr.live
        assert r["state"] == "queued"
        env.mgr.adapter.usage = fresh  # the next poll works
        await env.mgr.poll_usage("default", force=True)  # drains the queue
        await env.until(lambda: not env.mgr.queued() and not env.mgr.live)

    async def fresh(seat):
        return good(env)

    run(go())
    assert len(env.q("SELECT id FROM run")) == 1 and not env.mgr.queued()


def test_metering_off_keeps_the_old_behaviour(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    assert not env.mgr.metering and env.mgr.stale_block("default") is None

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        assert r["state"] != "queued"
        await env.until(lambda: not env.mgr.live)

    run(go())


def test_adapter_without_usage_is_not_metered(env):
    env.mgr.poll_on_start = True
    if hasattr(env.mgr.adapter, "usage"):
        env.mgr.adapter.usage = None
    assert not env.mgr.metering and env.mgr.stale_block("default") is None


def test_local_seat_is_exempt(env):
    metering(env, lambda: None)
    assert env.mgr.stale_block("local:box") is None
    assert "no usage reading" in env.mgr.stale_block("default")


def test_stale_reason_names_the_age(env):
    metering(env, lambda: None)
    env.mgr.seats["default"] = {"windows": {}, "read_at": env.now - 17 * 60 - 20}
    assert env.mgr.stale_block("default") == "seat default usage reading is 17 min old; waiting for a fresh reading"


def test_refresh_reading_times_out_on_a_hung_poll(env):
    metering(env, lambda: None)

    async def hang(seat):
        await asyncio.sleep(3600)

    env.mgr.adapter.usage = hang
    run(env.mgr.refresh_reading("default", timeout_s=0.05))  # returns, does not raise
    assert env.mgr.meter()[0]["poll_error"] == "timeout"


def test_resume_triggers_a_poll(env):
    calls = metering(env, lambda: good(env))
    env.mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.95, "resets_at": env.now + 10}},
                                "read_at": env.now, "fails": 1, "paused_until": env.now + 10}

    async def go():
        await env.mgr._resume_seat("default")
        await env.until(lambda: calls)

    run(go())
    assert calls == ["default"]


def test_dispatcher_waits_on_a_stale_seat_then_starts(ready3):  # noqa: F811
    f = ready3
    mgr = f.c.app.state.runs
    mgr.poll_on_start = True
    state = {"windows": None}

    async def usage(seat):
        return state["windows"]

    mgr.adapter.usage = usage
    mgr.seats["default"] = {"windows": {}, "read_at": mgr._clock() - 17 * 60}
    s = f.ok(f.get("/build/dispatcher"))
    assert s["next"] is None
    assert all(w["reason"] == "seat default usage reading is 17 min old; waiting for a fresh reading"
               for w in s["waiting"])
    r = f.ok(f.post("/build/dispatcher/pass"))  # the pass polls first, gets nothing, still waits
    assert r["started"] == []
    state["windows"] = {"five_hour": {"utilization": 0.2, "resets_at": mgr._clock() + 3600, "status": "allowed"}}
    mgr.seats["default"]["polled_at"] = mgr._clock() - 1000
    r = f.ok(f.post("/build/dispatcher/pass"))
    assert r["started"]


def win(u, resets):
    return {"five_hour": {"utilization": u, "resets_at": resets, "status": "allowed"}}


def test_jittered_reset_time_is_the_same_window_and_the_new_reading_wins():
    from moshpit.runs.manager import newer_windows
    old = win(0.327, 1_797_128_400.98)
    out = newer_windows(old, win(0.54, 1_797_128_399.75))  # 1.2 s earlier on every poll
    assert out["five_hour"]["utilization"] == 0.54


def test_a_window_hours_earlier_is_still_dropped():
    from moshpit.runs.manager import newer_windows
    old = win(0.0, 2_000_000.0)
    assert newer_windows(old, win(0.56, 2_000_000.0 - 3 * 3600)) == old


def test_poll_with_jitter_refreshes_the_reading(env):
    metering(env, lambda: win(0.54, env.now + 3599))
    env.mgr.seats["default"] = {"windows": win(0.327, env.now + 3600), "read_at": env.now - 5000}
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.utilization("default") == 0.54 and not env.mgr.reading("default")["stale"]


def test_read_at_is_not_refreshed_when_every_window_is_dropped(env):
    metering(env, lambda: win(0.9, env.now - 5 * 3600))  # an old window
    env.mgr.seats["default"] = {"windows": win(0.2, env.now + 3600), "read_at": env.now - 5000}
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.seats["default"]["read_at"] == env.now - 5000
    assert env.mgr.reading("default")["stale"] and env.mgr.utilization("default") == 0.2
    assert env.mgr.meter()[0]["poll_error"]
