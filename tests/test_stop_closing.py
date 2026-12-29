"""Once a run begins to close, it takes no more messages: a send or a redirect is refused with a reason, so the text
stays with its sender. It is never accepted and then lost."""

import asyncio

import pytest

from moshpit.runs.manager import RunError
from moshpit.workers.base import Decision
from tests.fakes import init_msg, result_msg
from tests.test_runs import env, hang_behavior, run  # noqa: F401  (env is a fixture)
from tests.test_stop_all_starts import flow_of
from tests.waiting import WAIT_S


async def idle(client, text):
    yield init_msg()
    yield result_msg()


def held(env, call):  # noqa: F811
    """Make the client's `call` wait: the run is then closing for as long as the test needs."""
    begun, release = asyncio.Event(), asyncio.Event()
    client = env.sdk.clients[-1]
    real = getattr(client, call)

    async def slow():
        begun.set()
        await release.wait()
        await real()

    setattr(client, call, slow)
    return begun, release


async def refused(env, run_id):  # noqa: F811
    """Both ways of sending say no, and nothing was queued or cut."""
    cuts = env.sdk.clients[-1].interrupted
    for send in (env.mgr.send_message, env.mgr.redirect):
        with pytest.raises(RunError) as e:
            await send("demo", run_id, "one more thing", person=True)
        assert (e.value.code, "is ending" in e.value.message) == ("RUN_NOT_ACTIVE", True)
    assert env.mgr.outbox("demo", run_id) == [] and env.sdk.clients[-1].interrupted == cuts


async def working(env):  # noqa: F811
    first = await env.mgr.start_run("demo", "A-05", env.task("work", "ready"))
    await env.settle()
    return first["id"]


@pytest.mark.parametrize("how", ["moshpit", "a person", "the role"])
@pytest.mark.parametrize("turn", ["idle", "mid-turn"])
def test_a_run_that_is_being_stopped_takes_no_message(env, how, turn):  # noqa: F811
    env.sdk.behavior = idle if turn == "idle" else hang_behavior()

    async def go():
        run_id = await working(env)
        begun, release = held(env, "disconnect" if turn == "idle" else "interrupt")
        stop = asyncio.create_task(env.mgr.stop_role("demo", "backend-dev") if how == "the role" else
                                   env.mgr.stop("demo", run_id, by_moshpit=how == "moshpit"))
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        await refused(env, run_id)
        release.set()
        await stop
        assert await env.mgr.deliver("demo", run_id, "one more thing") is False  # the run is gone: the sender hears it

    run(go())


def test_a_run_that_is_stopped_for_taking_too_long_takes_no_message(env):  # noqa: F811
    env.sdk.behavior = hang_behavior()

    async def go():
        run_id = await working(env)
        begun, release = held(env, "interrupt")
        flow = flow_of(env)
        flow.wait_run_s = 0.05
        ending = asyncio.create_task(flow._wait_run_end("demo", run_id))  # the step after a builder that said done
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        await refused(env, run_id)
        release.set()
        await ending

    run(go())


def test_a_run_that_is_ended_for_silence_takes_no_message(env):  # noqa: F811
    env.sdk.behavior = hang_behavior()

    async def go():
        run_id = await working(env)
        begun, release = held(env, "interrupt")
        env.now += 31 * 60
        ending = asyncio.create_task(env.mgr.end_silent())
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        await refused(env, run_id)
        with pytest.raises(RunError) as e:  # not only a person's: what moshpit or a tool sends would be lost too
            await env.mgr.send_message("demo", run_id, "one more thing")
        assert e.value.code == "RUN_NOT_ACTIVE"
        release.set()
        await ending

    run(go())


def test_a_run_denied_at_the_stuck_gate_takes_no_message(env):  # noqa: F811
    env.sdk.behavior = idle
    env.mgr.idle_nudge = True
    env.gate.decisions = {"stuck": Decision(False, "stop it")}

    async def go():
        first = await env.mgr.start_run("demo", "A-05", env.task())
        begun, release = held(env, "disconnect")
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        await refused(env, first["id"])
        release.set()

    run(go())


@pytest.mark.parametrize("how", ["a person stops it", "it took too long", "it went silent"])
def test_a_run_that_begins_to_close_during_a_redirect_leaves_the_text_with_the_sender(env, how):  # noqa: F811
    env.sdk.behavior = hang_behavior()

    async def go():
        run_id = await working(env)
        begun, release = held(env, "interrupt")
        redirect = asyncio.create_task(env.mgr.redirect("demo", run_id, "one more thing", person=True))
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        if how == "it took too long":
            flow = flow_of(env)
            flow.wait_run_s = 0.05
            ending = asyncio.create_task(flow._wait_run_end("demo", run_id))
            await env.until(lambda: env.mgr.live[("demo", run_id)].ending)
        elif how == "it went silent":
            env.now += 31 * 60
            ending = asyncio.create_task(env.mgr.end_silent())
            await asyncio.sleep(0)
        else:
            ending = asyncio.create_task(env.mgr.stop("demo", run_id))
            await asyncio.sleep(0)
        release.set()
        with pytest.raises(RunError) as e:
            await redirect
        assert e.value.code == "RUN_NOT_ACTIVE"
        await ending

    run(go())


def test_a_run_that_ends_altogether_during_a_redirect_says_the_text_was_not_sent(env):  # noqa: F811
    crash = asyncio.Event()

    async def dies(client, text):
        yield init_msg()
        await crash.wait()
        raise RuntimeError("the agent process died")

    env.sdk.behavior = dies

    async def go():
        run_id = await working(env)
        begun, release = held(env, "interrupt")
        redirect = asyncio.create_task(env.mgr.redirect("demo", run_id, "one more thing", person=True))
        await asyncio.wait_for(begun.wait(), WAIT_S)  # the usual wait (tests/waiting.py)
        crash.set()
        await env.until(lambda: not env.mgr.live)
        release.set()
        with pytest.raises(RunError) as e:
            await redirect
        assert (e.value.code, "not sent" in e.value.message) == ("RUN_NOT_ACTIVE", True)

    run(go())
