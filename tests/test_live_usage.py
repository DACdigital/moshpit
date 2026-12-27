"""While a turn runs, each model call leaves a progress record with its numbers. The records are not usage: the
usage rows, which cost, seat limits and the run totals read, are written only as before."""

import asyncio

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from moshpit import db
from moshpit.events import append_run_event
from moshpit.gates.client import EngineGate
from moshpit.runs.routes import list_runs_data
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


def figures(env, rid):
    """(calls, in, out, average context, max context) of the run in the list."""
    r = next(r for r in list_runs_data(env.mgr, "demo")["items"] if r["id"] == rid)
    return r["calls"], r["tokens_in"], r["tokens_out"], r["avg_context"], r["max_context"]


def bigger_call_msg(mid, out):
    msg = call_msg(mid, out)
    msg.usage["cache_read_input_tokens"] = 3000
    return msg


@pytest.mark.parametrize("fails", [False, True], ids=["ends", "fails"])
def test_the_run_list_counts_the_running_turn_once_and_the_stored_turns_as_before(env, fails):
    gates = [asyncio.Event(), asyncio.Event()]
    turns = []

    async def behavior(client, text):
        turns.append(text)
        yield init_msg()
        if len(turns) == 1:
            yield call_msg("m1", 1)
            yield call_msg("m1", 7)  # one call, told twice: its latest numbers count
            yield bigger_call_msg("m2", 2)
            await gates[0].wait()
            yield result_msg(tokens=(200, 9))
        else:
            yield call_msg("m3", 4)
            await gates[1].wait()
            if fails:
                raise RuntimeError("gone")
            yield result_msg(tokens=(100, 4))

    env.sdk.behavior = behavior

    async def go():
        rid = (await env.mgr.start_run("demo", "A-05", env.task()))["id"]
        await env.until(lambda: len(progress(env, rid)) == 3)
        assert figures(env, rid) == (2, 200, 9, 2150, 3150)
        assert env.q(ROWS) == []  # budgets and caps read the rows: a list read writes nothing
        gates[0].set()
        await env.until(lambda: env.events(rid, "turn_end"))
        assert figures(env, rid) == (2, 200, 9, 2150, 3150)
        await env.mgr.send_message("demo", rid, "go on")
        await env.until(lambda: len(progress(env, rid)) == 4)
        assert figures(env, rid) == (3, 300, 13, 1817, 3150)  # the stored turn and the call of the running one
        gates[1].set()
        await env.until(lambda: env.events(rid, "error") if fails else len(env.q(ROWS)) == 2)
        if not fails:
            await env.mgr.stop("demo", rid)
        await env.until(lambda: env.run(rid)["status"] != "running")
        # a turn that ended without a total leaves its calls uncounted
        assert figures(env, rid)[:3] == ((2, 200, 9) if fails else (3, 300, 13))

    asyncio.run(go())


@pytest.mark.parametrize("kind", ["usage", "turn_end"])
def test_a_turn_total_or_end_takes_the_place_of_its_calls_in_the_list(env, kind):
    async def behavior(client, text):
        yield init_msg()
        yield call_msg("m1", 1)
        await asyncio.Event().wait()

    env.sdk.behavior = behavior

    async def go():
        rid = (await env.mgr.start_run("demo", "A-05", env.task()))["id"]
        await env.until(lambda: figures(env, rid)[0] == 1)
        conn = db.connect(env.db_path)
        try:
            append_run_event(conn, env.bus, "demo", rid, kind, {})
        finally:
            conn.close()
        assert figures(env, rid) == (0, 0, 0, 0, 0)
        await env.mgr.stop("demo", rid)

    asyncio.run(go())
