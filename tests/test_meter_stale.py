"""A seat reading that is too old is unknown: nothing new starts on the seat."""

import asyncio

import pytest

from tests.run_env import Env
from tests.test_dispatcher import ready3  # noqa: F401  (fixture)
from tests.test_runs import finish_behavior, run
from tests.waiting import until_async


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
    why = env.mgr.stale_block("default")
    assert why.startswith("seat default usage reading is 17 min old; waiting for a fresh reading")
    assert "MOSHPIT_METER_STALE_S=0" in why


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
    assert all(w["reason"].startswith("seat default usage reading is 17 min old; waiting for a fresh reading")
               and "MOSHPIT_METER_STALE_S=0" in w["reason"] for w in s["waiting"])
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


def test_unknown_seat_is_never_polled_with_the_default_login(env):
    calls = metering(env, lambda: good(env))
    run(env.mgr.poll_usage("ghost", force=True))
    assert calls == []
    m = [x for x in env.mgr.meter() if x["seat"] == "ghost"][0]
    assert m["poll_error"] == "unknown seat" and m["stale"]


def test_seat_is_resolved_from_the_user_row_before_any_launch(env):
    env.conn.execute("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES"
                     " ('u2', 'uid-u2', 'Second', '/seats/second', 'now')")
    env.conn.commit()
    got = []

    async def usage(seat):
        got.append((seat.user_id, seat.config_dir))
        return good(env)

    metering(env, lambda: None)
    env.mgr.adapter.usage = usage
    assert "u2" not in env.mgr.known_seats
    run(env.mgr.poll_usage("u2", force=True))
    assert got == [("u2", "/seats/second")] and "u2" in env.mgr.known_seats
    assert not env.mgr.reading("u2")["stale"]


def test_stale_rule_off_with_zero(env):
    metering(env, lambda: None)
    env.mgr.stale_s = 0
    assert env.mgr.stale_block("default") is None
    assert env.mgr.meter() == [] or not env.mgr.meter()[0]["stale"]


def test_stale_limit_is_raised_when_not_above_the_poll_interval(env):
    env.mgr.stale_s = 300
    env.mgr.align_stale(300)
    assert env.mgr.stale_s == 900
    env.mgr.stale_s = 0
    env.mgr.align_stale(300)
    assert env.mgr.stale_s == 0


def test_meter_with_metering_off_is_not_stale(env):
    env.mgr.seats["default"] = {"windows": {}}
    m = env.mgr.meter()[0]
    assert m["metering"] is False and m["stale"] is False


def test_queued_run_on_a_stale_seat_is_retried_after_poll_min_s_and_drains(env):
    env.sdk.behavior = finish_behavior()
    env.mgr.poll_min_s = 0.05
    tid = env.task()
    state = {"ok": False}
    calls = metering(env, lambda: good(env) if state["ok"] else None)

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: len(calls) >= 2)  # first poll, then the timed retry
        assert r["state"] == "queued" and not env.mgr.live
        state["ok"] = True  # the seat recovers; nobody calls the manager again
        await env.until(lambda: not env.mgr.queued() and not env.mgr.live and env.q("SELECT id FROM run"))

    run(go())


def test_always_dropped_polls_recover_after_a_real_reset(env):
    metering(env, lambda: None)
    old = env.now + 3600
    env.mgr.seats["default"] = {"windows": win(0.9, old), "read_at": env.now - 5000}
    new = {"v": win(0.95, old - 3 * 3600)}
    env.mgr.adapter.usage = lambda seat: _ret(new["v"])
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.reading("default")["stale"]
    env.now += 3700  # the 5 h window resets; the poll now reports the next window
    new["v"] = win(0.02, env.now + 5 * 3600)
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.utilization("default") == 0.02 and not env.mgr.reading("default")["stale"]
    assert env.mgr.meter()[0]["poll_error"] is None


def test_real_reset_after_a_jittered_reading(env):
    from moshpit.runs.manager import newer_windows
    t = 1_797_128_400.98
    a = newer_windows(win(0.5, t), win(0.54, t - 1.2))
    b = newer_windows(a, win(0.0, t + 5 * 3600 - 1.2))
    assert b["five_hour"]["utilization"] == 0.0


async def _ret(v):
    return v


def test_meter_loop_covers_queued_and_active_agent_seats(env):
    env.conn.execute("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES"
                     " ('u3', 'uid-u3', 'Third', '/seats/third', 'now')")
    env.conn.execute("UPDATE agent SET seat_user_id = 'u3' WHERE id = 'A-05'")
    env.conn.commit()
    metering(env, lambda: good(env))
    assert "u3" in env.mgr._meter_seats() and "default" in env.mgr._meter_seats()


def test_concurrent_polls_of_one_seat_are_serialised(env):
    running, peak = {"n": 0}, {"n": 0}

    async def usage(seat):
        running["n"] += 1
        peak["n"] = max(peak["n"], running["n"])
        await asyncio.sleep(0.01)
        running["n"] -= 1
        return good(env)

    metering(env, lambda: None)
    env.mgr.adapter.usage = usage

    async def go():
        await asyncio.gather(*(env.mgr.poll_usage("default", force=True) for _ in range(3)))

    run(go())
    assert peak["n"] == 1


def test_cancel_is_not_recorded_as_a_timeout(env):
    metering(env, lambda: None)

    polling = []

    async def hang(seat):
        polling.append(seat)
        await asyncio.sleep(3600)

    env.mgr.adapter.usage = hang

    async def go():
        t = asyncio.create_task(env.mgr.poll_usage("default", force=True))
        await until_async(lambda: polling, "the poll started")
        t.cancel()
        with __import__("contextlib").suppress(asyncio.CancelledError):
            await t

    run(go())
    assert not env.mgr.seats["default"].get("poll_error")


def test_dispatcher_does_not_wait_on_a_stale_seat_for_a_local_agent(ready3):  # noqa: F811
    f = ready3
    mgr = f.c.app.state.runs
    mgr.poll_on_start = True

    async def usage(seat):
        return None

    mgr.adapter.usage = usage
    mgr.seats["default"] = {"windows": {}, "read_at": None}
    flow = f.c.app.state.flow
    with flow.conn() as c:
        pid = c.execute("SELECT id FROM project").fetchone()["id"]
        c.execute("UPDATE role SET model = 'local:box' WHERE project_id = ?", (pid,))
        c.commit()
    s = f.ok(f.get("/build/dispatcher"))
    assert not any("usage reading" in (w["reason"] or "") for w in s["waiting"])
