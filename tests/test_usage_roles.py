"""Per call usage recording, usage by role, the lead flags, and no review by the lead."""

import asyncio

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from moshpit import db
from moshpit.gates.client import EngineGate
from moshpit.runs.manager import RunError
from moshpit.runs.routes import usage_by_role
from tests.fakes import init_msg, result_msg
from tests.run_env import Env


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.mgr.gate = EngineGate(e.db_path, e.bus)
    yield e
    e.close()


def call_msg(mid, inp, cread, cwrite, out=5):
    return AssistantMessage(content=[TextBlock(text="x")], model="m", message_id=mid,
                            usage={"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cread,
                                   "cache_creation_input_tokens": cwrite})


def test_usage_record_keeps_calls_and_context_per_call(env):
    async def behavior(client, text):
        yield init_msg()
        yield call_msg("m1", 100, 1000, 50)
        yield call_msg("m1", 100, 1000, 50)  # the same call again (second content block): counted once
        yield call_msg("m2", 10, 3000, 0)
        await client.options.mcp_servers["moshpit"]["tools"].done("ok", [])
        yield result_msg(tokens=(110, 10))

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running")

    asyncio.run(go())
    u = env.q("SELECT calls, context_sum, context_max, tokens_in, tokens_cache_read FROM usage_record")
    assert u == [{"calls": 2, "context_sum": 1150 + 3010, "context_max": 3010, "tokens_in": 110, "tokens_cache_read": 3}]
    role = usage_by_role(env.mgr, "demo")["roles"][0]
    assert role["role"] == "backend-dev" and role["calls"] == 2 and role["avg_context"] == 2080
    assert role["max_context"] == 3010


def seed(env, rid, agent, ts, tin, tout, cr, cw, calls, csum, cmax, model="m"):
    now = db.now()
    env.conn.execute("INSERT OR IGNORE INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                     " VALUES ('demo', ?, ?, ?, 'plan', ?, ?)", (rid, db.new_uid(), agent, now, now))
    env.conn.execute(
        "INSERT INTO usage_record (project_id, uid, run_id, ts, model, tokens_in, tokens_out, tokens_cache_read,"
        " tokens_cache_write, calls, context_sum, context_max, created_at) VALUES ('demo',?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.new_uid(), rid, ts, model, tin, tout, cr, cw, calls, csum, cmax, now))
    env.conn.commit()


def roles_of(env):
    return {r["role"]: r["id"] for r in env.q("SELECT id, role_id AS role FROM agent WHERE project_id='demo'")[::-1]}


def test_summary_math_since_and_flags(env):
    a = {r["role_id"]: r["id"] for r in env.q("SELECT id, role_id FROM agent WHERE project_id='demo'")}
    lead, dev = a["lead"], a["backend-dev"]
    seed(env, "L.1", lead, "2026-12-01T10:00:00+00:00", 100, 50, 800, 50, 4, 400_000, 120_000)  
    seed(env, "L.2", lead, "2026-12-05T10:00:00+00:00", 100, 0, 0, 0, 2, 200_000, 110_000)
    seed(env, "D.1", dev, "2026-12-02T10:00:00+00:00", 500, 500, 1000, 1000, 10, 100_000, 20_000)  
    s = usage_by_role(env.mgr, "demo")
    by = {r["role"]: r for r in s["roles"]}
    assert by["lead"]["runs"] == 2 and by["lead"]["calls"] == 6 and by["lead"]["input"] == 200
    assert by["lead"]["avg_context"] == 100_000 and by["lead"]["max_context"] == 120_000
    assert by["lead"]["share"] == 0.2683 and by["backend-dev"]["share"] == 0.7317
    assert s["lead_avg_context"] == 100_000 and s["lead_avg_context_max"] == 150_000
    assert s["lead_share_ok"] is True and s["lead_avg_context_ok"] is True
    # since drops the first records
    s = usage_by_role(env.mgr, "demo", since="2026-12-03T00:00:00+00:00")
    assert [r["role"] for r in s["roles"]] == ["lead"] and s["lead_share_ok"] is False  # lead is all of it
    assert s["lead_avg_context"] == 100_000
    # a "+" lost in a URL still parses
    assert usage_by_role(env.mgr, "demo", since="2026-12-03T00:00:00 00:00")["roles"][0]["role"] == "lead"
    # a lower threshold in project.yaml flips the context flag
    y = env.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "lead:\n  avg_context_max: 90000\n")
    s = usage_by_role(env.mgr, "demo")
    assert s["lead_avg_context_max"] == 90_000 and s["lead_avg_context_ok"] is False


def test_no_usage_gives_an_empty_summary_with_ok_flags(env):
    s = usage_by_role(env.mgr, "demo")
    assert s["roles"] == [] and s["lead_share_ok"] is True and s["lead_avg_context_ok"] is True
    with pytest.raises(RunError):
        usage_by_role(env.mgr, "demo", since="yesterday")


def test_the_lead_cannot_file_a_review(env):
    seen = []

    async def behavior(client, text):
        yield init_msg()
        try:
            await client.options.mcp_servers["moshpit"]["tools"].review_report("approve", "fine", [])
        except ValueError as e:
            seen.append(str(e))
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_lead("demo", "review T-1 please")
        await env.until(lambda: seen)
        await env.mgr.stop_all()

    asyncio.run(go())
    assert "delegates reviews" in seen[0]


def test_lead_is_found_by_the_projects_lead_role_not_by_the_name(env):
    a = {r["role_id"]: r["id"] for r in env.q("SELECT id, role_id FROM agent WHERE project_id='demo'")}
    seed(env, "L.1", a["lead"], "2026-12-01T10:00:00+00:00", 100, 0, 0, 0, 2, 400_000, 300_000)
    seed(env, "D.1", a["backend-dev"], "2026-12-01T10:00:00+00:00", 900, 0, 0, 0, 2, 10, 10)
    assert usage_by_role(env.mgr, "demo")["lead_avg_context_ok"] is False  # the default lead is "lead"
    env.conn.execute("UPDATE project SET lead_role = 'backend-dev' WHERE id = 'demo'")
    env.conn.commit()
    s = usage_by_role(env.mgr, "demo")
    assert s["lead_avg_context"] == 5 and s["lead_avg_context_ok"] is True and s["lead_share_ok"] is False


def test_since_with_offset_and_z_is_compared_in_utc(env):
    a = {r["role_id"]: r["id"] for r in env.q("SELECT id, role_id FROM agent WHERE project_id='demo'")}
    seed(env, "D.1", a["backend-dev"], "2026-12-01T10:30:00+00:00", 5, 0, 0, 0, 1, 5, 5)
    names = lambda since: [r["role"] for r in usage_by_role(env.mgr, "demo", since=since)["roles"]]  # noqa: E731
    assert names("2026-12-01T10:00:00Z") == ["backend-dev"]
    assert names("2026-12-01T11:00:00Z") == []
    assert names("2026-12-01T12:00:00+02:00") == ["backend-dev"]  # 10:00 UTC
    assert names("2026-12-01T13:00:00+02:00") == []  # 11:00 UTC
    assert usage_by_role(env.mgr, "demo", since="2026-12-01T12:00:00+02:00")["since"] == "2026-12-01T10:00:00+00:00"
