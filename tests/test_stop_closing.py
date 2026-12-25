"""While moshpit ends a run, the run takes no more messages: a send is refused with a reason, not accepted and lost."""

import asyncio

import pytest

from moshpit.runs.manager import RunError
from tests.fakes import init_msg, result_msg
from tests.test_runs import env, run  # noqa: F401  (env is a fixture)


async def idle(client, text):
    yield init_msg()
    yield result_msg()


@pytest.mark.parametrize("how", ["send", "redirect"])
def test_a_message_while_moshpit_ends_the_run_is_refused(env, how):  # noqa: F811
    env.sdk.behavior = idle
    tid = env.task("work", "ready")

    async def go():
        first = await env.mgr.start_run("demo", "A-05", tid)
        await env.settle()
        closing, release = asyncio.Event(), asyncio.Event()

        async def slow_close():
            closing.set()
            await release.wait()

        env.sdk.clients[-1].disconnect = slow_close
        stop = asyncio.create_task(env.mgr.stop("demo", first["id"], by_moshpit=True))
        await asyncio.wait_for(closing.wait(), 10)
        with pytest.raises(RunError) as refused:
            send = env.mgr.send_message if how == "send" else env.mgr.redirect
            await send("demo", first["id"], "one more thing")
        assert (refused.value.code, "is ending" in refused.value.message) == ("RUN_NOT_ACTIVE", True)
        release.set()
        await stop
        assert await env.mgr.deliver("demo", first["id"], "one more thing") is False  # the run is gone: the sender hears it

    run(go())
