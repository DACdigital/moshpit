"""What waits for a usage reset, a paused run or a queued one, goes on also when the computer slept meanwhile: the
wait looks at the clock in short steps instead of sleeping once until the reset.

Manager with a fake clock: a step of the wait moves it, and a test can move it further, as a slept computer does."""

import asyncio

import pytest

from tests.run_env import Env
from tests.test_runs import hang_behavior, run

RESET_IN = 3600.0
BACKOFF = 15.0  # the first pause: 30 s, times the lowest jitter the test environment picks
STEP = 60.0


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.sdk.behavior = hang_behavior()
    yield e
    e.close()


def paused(env, on_step=lambda n, seat: None, hang_at=None):
    """Pause the seat of a live run and give back what happened once it went on (or once step `hang_at` hangs):
    the steps of the wait and the time that passed on the clock."""
    task, steps, out = env.task(), [], {}

    async def scenario():
        await env.mgr.start_run("demo", "A-05", task)
        await env.until(lambda: env.sdk.clients)
        lv = env.mgr.live[("demo", "A-05.1")]
        start = env.now

        async def sleep(s):
            if s <= 0:
                return await asyncio.sleep(0)
            steps.append(s)
            if len(steps) == hang_at:
                await asyncio.Event().wait()
            env.now += s
            on_step(len(steps), env.mgr.seats["default"])
            await asyncio.sleep(0)

        env.mgr._sleep = sleep
        await env.mgr._pause_seat("default", env.now + RESET_IN)
        timer = env.mgr._timers["resume:default"]
        if hang_at:
            await env.until(lambda: len(steps) == hang_at)
        else:
            await env.until(lambda: not lv.paused)
        out.update(steps=list(steps), passed=env.now - start)
        await env.mgr.stop_all()
        await env.settle()
        out.update(timer_done=timer.done(), steps_after=len(steps))

    run(scenario())
    return out


def test_without_a_jump_the_run_goes_on_at_the_reset_plus_the_backoff_in_short_steps(env):
    out = paused(env)
    assert out["passed"] == RESET_IN + BACKOFF and max(out["steps"]) <= STEP


def test_a_clock_that_jumps_past_the_reset_is_seen_within_one_step(env):
    def slept(n, seat):
        if n == 1:
            env.now += 8 * 3600

    out = paused(env, slept)
    assert len(out["steps"]) == 1 and out["steps"][0] <= STEP


def test_a_reset_moved_later_during_the_wait_is_waited_for_and_the_backoff_counts_once(env):
    def later(n, seat):
        if n == 3:
            seat["paused_until"] += 600

    assert paused(env, later)["passed"] == RESET_IN + BACKOFF + 600


def test_a_reset_cleared_during_the_wait_ends_it(env):
    def cleared(n, seat):
        if n == 3:
            seat["paused_until"] = None

    assert paused(env, cleared)["passed"] == 3 * STEP


def test_a_stop_of_the_server_ends_the_wait(env):
    out = paused(env, hang_at=2)
    assert out["timer_done"] and out["steps_after"] == 2


def test_a_queued_run_starts_within_one_step_when_the_computer_slept_over_the_reset(env):
    env.mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.9, "resets_at": env.now + RESET_IN}}}
    task, steps, out = env.task(), [], {}

    async def sleep(s):
        steps.append(s)
        env.now += s + (8 * 3600 if len(steps) == 1 else 0)
        await asyncio.sleep(0)

    env.mgr._sleep = sleep

    async def scenario():
        assert (await env.mgr.start_run("demo", "A-05", task))["state"] == "queued"
        await env.until(lambda: env.sdk.clients)
        out["steps"] = list(steps)
        await env.mgr.stop_all()

    run(scenario())
    assert len(out["steps"]) == 1 and out["steps"][0] <= STEP
