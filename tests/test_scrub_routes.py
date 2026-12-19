"""One scrubber, applied where an exception becomes text. Two tables close the class:

- every route that turns an exception into stored text (start, queued start, `_fail_start`, driver crash, lead
  switch, the `_finish` handoff, the adapter's own `crashed` event) is raised with a fake path, a Bearer token, an
  sk-ant key and an AKIA key; none may survive in any run event, audit row, agent row, task row or the adapter event,
  and the exception type must;
- the scrubber's own table of what it must scrub and what must survive.
"""

import asyncio
import json

import pytest

from moshpit.privacy import short_reason
from moshpit.runs.manager import _short_reason
from tests import test_lead_handoff as lh
from tests import test_queued_start_failure as qs
from tests.fakes import FakeSDK, init_msg
from tests.run_env import Env

LEAK = ("cannot open /tmp/zz/secret.txt Bearer AbCdEfGhIjKlMnOpQrStUvWxYz0123456789 "
        "sk-ant-FAKEabcdefghijklmnop AKIAIOSFODNN7EXAMPLE")
SECRETS = ("/tmp/zz", "secret.txt", "AbCdEfGhIjKl", "sk-ant", "FAKEabc", "AKIAIOSFODNN7")


@pytest.fixture
def start_env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.conn.execute("UPDATE project SET max_parallel_agents = 1")
    e.conn.commit()
    yield e
    e.close()


@pytest.fixture
def lead_env(tmp_path, repo, monkeypatch):
    from moshpit.gates.client import EngineGate
    e = Env(tmp_path, repo, monkeypatch)
    e.mgr.gate = EngineGate(e.db_path, e.bus)
    yield e
    e.close()


def stored_text(env):
    """Every place a reason is stored: run events, audit rows, agent rows, task rows."""
    rows = []
    for sql in ("SELECT payload FROM run_event", "SELECT detail FROM audit_event", "SELECT * FROM agent",
                "SELECT * FROM task"):
        rows += [json.dumps(dict(r), default=str) for r in env.q(sql)]
    return "\n".join(rows)


# routes: each raises LEAK as `kind` and returns the env to read; the type name is what must stay ----------

def route_start(env, monkeypatch):
    async def go():
        qs.leaky_start(env, monkeypatch)
        r = await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.run(r["id"])["status"] == "failed", what="failed")
        await env.settle()
    qs.run(go())
    return "ConnectionError"


def route_fail_start(env, monkeypatch):
    async def go():
        qs.leaky_after_run_row(env, monkeypatch)
        with pytest.raises(ConnectionError):
            await env.mgr.start_run("demo", "A-05", env.task())
    qs.run(go())
    return "ConnectionError"


def route_queued_start(env, monkeypatch):
    async def go():
        tid = env.task()
        await qs.queue_behind_holder(env, tid)
        qs.leaky_start(env, monkeypatch)
        await qs.free_the_slot(env)
    qs.run(go())
    return "ConnectionError"


def route_queued_fail_start(env, monkeypatch):
    async def go():
        tid = env.task()
        await qs.queue_behind_holder(env, tid)
        qs.leaky_after_run_row(env, monkeypatch)
        await qs.free_the_slot(env)
    qs.run(go())
    return "ConnectionError"


def route_driver_crash(env, monkeypatch):
    async def events(handle):
        raise ConnectionError(LEAK)
        yield

    async def go():
        monkeypatch.setattr(env.mgr.adapter, "events", events)
        r = await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.run(r["id"])["status"] != "running", what="ended")
        await env.settle()
    qs.run(go())
    return "ConnectionError"


def route_lead_switch_launch(env, monkeypatch):
    def inject(env, monkeypatch):
        async def broken(e):
            raise ConnectionError(LEAK)

        monkeypatch.setattr(env.mgr, "_launch", broken)

    seen = lh.failed_switch(env, monkeypatch, inject)
    assert seen["errors"] and seen["audits"]
    return "ConnectionError"


def route_lead_switch_fresh_prompt(env, monkeypatch):
    """The fresh lead's first prompt raises inside the adapter: its own `crashed` event is what the switch reads."""
    from tests.fakes import FakeClient
    real = FakeClient.query
    handoff_run = env.mgr._handoff_run

    async def slow(live, overlap=False):
        new_id = await handoff_run(live, overlap)
        await env.until(lambda: ("demo", new_id) not in env.mgr.live)
        return new_id

    monkeypatch.setattr(env.mgr, "_handoff_run", slow)

    async def query(self, text):
        if len(env.sdk.clients) >= 2 and self is env.sdk.clients[-1]:
            raise RuntimeError(LEAK)
        await real(self, text)

    monkeypatch.setattr(FakeClient, "query", query)
    seen = lh.failed_switch(env, monkeypatch, lambda env, monkeypatch: None)
    assert seen["errors"] and seen["audits"]
    return "RuntimeError"


def route_finish_handoff(env, monkeypatch):
    from tests.test_runs import handoff_behavior
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0}]
    tid = env.task()
    real = env.mgr._launch
    calls = []

    async def broken(e):
        calls.append(e.run_id)
        if len(calls) == 2:
            raise ConnectionError(LEAK)
        await real(e)

    monkeypatch.setattr(env.mgr, "_launch", broken)

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.settle()
        await asyncio.sleep(0.05)

    asyncio.run(go())
    return "ConnectionError"


def route_seat_login(env, monkeypatch):
    """`_fail_start` called with the caller's own raw text (the seat login detail)."""
    from moshpit.workers.base import AuthStatus

    async def check(seat):
        return AuthStatus(False, None, LEAK)

    async def go():
        monkeypatch.setattr(env.mgr.adapter, "check", check)
        env.mgr.auth_check = True
        r = await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.run(r["id"])["status"] == "failed", what="failed")
        await env.settle()
    qs.run(go())
    return "seat login failed"


def route_handoff_note_unreadable(env, monkeypatch):
    """`_handoff_run`: the note cannot be read, and the run's `handoff` error event says why."""
    from moshpit.runs import manager
    from moshpit.safe_read import ReadError
    from tests.test_runs import handoff_behavior
    real = manager.read_text_safe

    def read(path, *a, **kw):
        if "/handoff/" in str(path):
            raise ReadError(f"note cannot be read: {LEAK}")
        return real(path, *a, **kw)

    monkeypatch.setattr(manager, "read_text_safe", read)
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.settle()
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert env.q("SELECT 1 FROM run_event WHERE kind = 'error' AND payload LIKE '%\"handoff\"%'")  # the event was written
    return "note cannot be read"


START_ROUTES = [route_start, route_fail_start, route_queued_start, route_queued_fail_start, route_driver_crash,
                route_seat_login]
LEAD_ROUTES = [route_lead_switch_launch, route_lead_switch_fresh_prompt, route_finish_handoff,
               route_handoff_note_unreadable]


@pytest.mark.parametrize("route", START_ROUTES + LEAD_ROUTES, ids=lambda r: r.__name__)
def test_no_route_that_turns_an_exception_into_text_keeps_a_path_or_a_token(route, request, monkeypatch):
    monkeypatch.setattr(qs, "LEAKY", LEAK)  # the shared fault injectors read these at call time
    monkeypatch.setattr(lh, "LEAKY", LEAK)
    env = request.getfixturevalue("start_env" if route in START_ROUTES else "lead_env")
    kind = route(env, monkeypatch)
    text = stored_text(env)
    assert kind in text, (route.__name__, "the type name is gone", text[-800:])
    for secret in SECRETS:
        assert secret not in text, (route.__name__, secret)


def test_the_adapters_own_crashed_event_keeps_no_path_or_token(tmp_path):
    from tests.test_claude_adapter import spec
    from moshpit.workers.claude import ClaudeAdapter

    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError(LEAK)

    a = ClaudeAdapter(FakeSDK(behavior))

    async def go():
        h = await a.start(spec(tmp_path))
        return [e async for e in a.events(h)]

    text = json.dumps([e.data for e in asyncio.run(go()) if e.kind == "error"])
    assert "RuntimeError" in text and "crashed" in text
    for secret in SECRETS:
        assert secret not in text, secret


# the scrubber itself ----------------------------------------------------------------------------------------

MUST_SCRUB = [
    ("boom sk-ant-abcdefghijklmnopqrstuvwxyz tail", "sk-ant"),  # no digit
    ("boom sk-ant-FAKEabcdefghijklmnop tail", "sk-ant"),
    ("boom sk-shortkey1 tail", "sk-shortkey1"),  # `sk-` plus 8 token characters
    ("boom SK-ABCDEFGH12345 tail", "SK-ABCDEFGH12345"),  # prefixes in any case
    ("boom GHP_abc Gho_abc Github_Pat_abc GLPAT-abc XOXB-abc tail", "abc"),
    ("boom ABCDEFGHIJKLMNOPQRSTUVWXYZ tail", "ABCDEFGHIJ"),  # 26 letters, no digit
    ("bad key AKIAIOSFODNN7EXAMPLE: denied", "AKIAIOSFODNN7"),
    ("bad ref 0123456789abcdef0123456789abcdef01234567: gone", "0123456789abcdef"),  # a 40-hex sha
    ("Bearer AbCdEfGhIjKlMnOpQrStUvWxYz0123456789 x", "AbCdEfGhIj"),
    ("ConnectionError: AbCdEfGhIjKlMnOpQrStUvWxYz0123456789: x", "AbCdEfGhIj"),  # only the leading name is spared
    ("AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEf: denied", "AbCdEfGhIj"),  # a long name that is not an exception
    ("Token0123456789abcdefghijkl: denied", "Token0123456789"),
    ("AbcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzError: x", "Abcdefghijklmnopqrstuvwxyzabc"),  # over 40
    ("see /usr/lib/python3/x.py and /var/log/y and /tmp/zz/secret.txt", "/usr"),
    ("first line\nsecond line has sk-ant-abcdefghijklmnopqrstuvwxyz", "second"),
]
MUST_SURVIVE = [
    "ConnectionError: x",
    "OSError: boom",
    "json.decoder.JSONDecodeError: Expecting value",
    "KeyboardInterrupt: stop",
    "ConnectionError: boom, retry later",
    "import sk-learn failed for sk-test and risk-free",
    "it is a skill, a ghost and a glpat of nothing",
    "the fresh session did not start",
    "stopped during the switch",
]


@pytest.mark.parametrize("scrub", [short_reason, _short_reason], ids=["privacy", "manager_alias"])
def test_the_scrubber_table(scrub):
    for text, gone in MUST_SCRUB:
        out = scrub(text)
        assert gone not in out, (text, out)
    for text in MUST_SURVIVE:
        assert scrub(text) == text, text
    assert len(scrub("x " * 300)) <= 200
