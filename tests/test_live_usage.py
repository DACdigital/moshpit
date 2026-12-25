"""While a turn runs, each model call leaves a progress record with its numbers. The records are not usage: the
usage rows, which cost, seat limits and the run totals read, are written only as before."""

import asyncio

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from moshpit.gates.client import EngineGate
from tests.fakes import init_msg, result_msg
from tests.run_env import Env


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.mgr.gate = EngineGate(e.db_path, e.bus)
    yield e
    e.close()


def call_msg(mid, out):
    return AssistantMessage(content=[TextBlock(text="x")], model="m", message_id=mid,
                            usage={"input_tokens": 100, "output_tokens": out, "cache_read_input_tokens": 1000,
                                   "cache_creation_input_tokens": 50})


def progress(env, rid):
    return [e for e in env.events(rid, "system") if e["event"] == "call_usage"]


def record(call, out):
    return {"kind": "system", "event": "call_usage", "call": call, "tokens_in": 100, "tokens_out": out,
            "cache_read": 1000, "cache_write": 50}


ROWS = "SELECT calls, context_sum, tokens_in, tokens_out FROM usage_record ORDER BY rowid"
TURN = [{"calls": 2, "context_sum": 2300, "tokens_in": 10, "tokens_out": 5}]  # the turn's own total


@pytest.mark.parametrize(("ending", "rows"), [("ends", TURN), ("is cut", TURN), ("fails", [])],
                         ids=["ends", "cut", "fails"])
def test_calls_are_told_during_the_turn_and_the_usage_rows_stay_as_before(env, ending, rows):
    release = asyncio.Event()

    async def behavior(client, text):
        yield init_msg()
        yield call_msg("m1", 1)
        yield call_msg("m1", 1)  # the next block of the same call, nothing new
        yield call_msg("m1", 7)  # the same call with more output
        yield call_msg("m2", 2)
        if ending == "is cut":
            await client._gate.wait()
        else:
            await release.wait()
        if ending == "fails":
            raise RuntimeError("gone")
        yield result_msg(subtype="error_during_execution" if ending == "is cut" else "success",
                         is_error=ending == "is cut")

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        rid = (await env.mgr.start_run("demo", "A-05", tid))["id"]
        await env.until(lambda: len(progress(env, rid)) == 3)
        assert progress(env, rid) == [record("m1", 1), record("m1", 7), record("m2", 2)]
        assert env.q(ROWS) == []
        if ending == "is cut":
            await env.mgr.interrupt("demo", rid)
        else:
            release.set()
        await env.until(lambda: env.events(rid, "error" if ending == "fails" else "turn_end"))
        if ending != "fails":  # a failed turn has ended the run already
            await env.mgr.stop("demo", rid)
        await env.until(lambda: env.run(rid)["status"] != "running")

    asyncio.run(go())
    assert env.q(ROWS) == rows
