"""The seat rule inside RunManager: every start path is checked once, the run uses the owner's seat, and the
product API key reaches the run env without leaking."""

import asyncio
import json
import logging
import sqlite3

import pytest
import yaml

from moshpit import seat
from moshpit.runs.manager import RunError, _env_cap
from tests.command_store import set_setting
from tests.run_env import Env
from tests.test_dispatcher import ready3  # noqa: F401  (fixture)

KEY = "run-path-key-a.*[b]\"'q(`9"


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.data = tmp_path / "data"
    yield e
    e.close()


def add_user(env, uid, name, config_dir=None):
    env.conn.execute("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES (?, ?, ?, ?, 'now')",
                     (uid, "uid-" + uid, name, config_dir))
    env.conn.commit()


def set_owner(env, uid):
    set_setting(env.conn, "seat_owner", uid)


def set_seat(env, uid, agents=None):
    sql = "UPDATE agent SET seat_user_id = ?" + (f" WHERE id IN ({','.join('?' * len(agents))})" if agents else "")
    env.conn.execute(sql, (uid, *(agents or [])))
    env.conn.commit()


def two_people(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")
    set_owner(env, "ada")
    set_seat(env, "bob")  # every agent is on Bob's seat


def refused(coro):
    with pytest.raises(RunError) as e:
        asyncio.run(coro)
    assert e.value.status == 409 and e.value.code == "SEAT_OWNER_MISMATCH"
    assert "Ada Owner" in e.value.message and "Bob Other" in e.value.message and "demo" in e.value.message
    assert "/" not in e.value.message  # no path in the text
    return e.value


def test_start_lead_is_refused_on_another_persons_seat(env):
    two_people(env)
    refused(env.mgr.start_lead("demo"))
    assert env.q("SELECT * FROM run") == []


def test_start_phase_run_is_refused_on_another_persons_seat(env):
    two_people(env)
    refused(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    assert env.q("SELECT * FROM run") == []


def test_start_run_is_refused_and_leaves_the_task_alone(env):
    two_people(env)
    tid = env.task()
    refused(env.mgr.start_run("demo", "A-05", tid))
    assert env.q("SELECT status FROM task WHERE id = ?", tid)[0]["status"] == "ready"


def test_resume_is_refused_on_another_persons_seat(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")
    set_owner(env, "ada")
    set_seat(env, "ada")
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, session_id, started_at, ended_at,"
                     " created_at) VALUES ('demo','A-02.1','u-1','A-02','build','finished','sess','now','now','now')")
    env.conn.commit()
    set_seat(env, "bob")
    refused(env.mgr.resume_run("demo", "A-02.1"))


def test_the_handoff_continuation_is_refused_on_another_persons_seat(env):
    two_people(env)
    agent = env.agent("A-01")
    with pytest.raises(RunError) as e:
        env.mgr._entry("demo", "A-01", "A-01.2", "go on", None, True, agent)
    assert e.value.code == "SEAT_OWNER_MISMATCH"


def test_a_queued_entry_is_refused_when_it_finally_launches(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")
    set_owner(env, "ada")
    set_seat(env, "ada")
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    set_seat(env, "bob")  # changed while the entry waited
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr._launch(entry))
    assert e.value.code == "SEAT_OWNER_MISMATCH"


def seat_changes_before_launch(env):
    """The start passes its first check, then the agent is set to another person's seat before the launch reads it."""
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")
    set_owner(env, "ada")
    set_seat(env, None)
    real_load, calls = env.mgr._load, []

    def change(*a, **k):
        calls.append(1)
        if len(calls) == 2:  # 1: start_run, 2: the launch
            set_seat(env, "bob")
        return real_load(*a, **k)

    env.mgr._load = change


def test_a_direct_start_refused_at_launch_is_a_409_and_gives_the_task_back(env):
    seat_changes_before_launch(env)
    tid = env.task()
    before = env.agent("A-05")
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_run("demo", "A-05", tid))
    assert (e.value.status, e.value.code) == (409, "SEAT_OWNER_MISMATCH")
    assert env.q("SELECT id FROM run") == [] and env.sdk.clients == [] and not env.mgr.live
    task = env.q("SELECT status, agent_id FROM task WHERE id = ?", tid)[0]
    assert task == {"status": "ready", "agent_id": None}  # not building without a run
    assert env.agent("A-05")["task_id"] == before["task_id"] and env.agent("A-05")["status"] == before["status"]


def test_a_queued_start_refused_at_launch_fails_the_agent_with_the_reason(env):
    seat_changes_before_launch(env)
    entry = env.mgr._entry("demo", "A-02", "A-02.1", "analyse", None, False, env.agent("A-02"))
    env.mgr._load(env.conn, "demo", "A-02", None)  # the first read; the next one is the launch
    env.mgr.queue.append(entry)
    asyncio.run(env.mgr._drain())
    a = env.agent("A-02")
    assert a["status"] == "failed" and "is set to the seat of Bob Other" in a["step"]
    assert env.sdk.clients == [] and not env.mgr.live and not env.mgr.queue  # no run started


def test_the_owners_own_agents_start(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    set_owner(env, "ada")
    set_seat(env, "ada")

    async def go():
        r = await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.mgr.stop_all()
        return r

    asyncio.run(go())
    assert env.run("A-02.1")["agent_id"] == "A-02"


# the run uses the owner's seat -----------------------------------------------------------------------

def test_an_agent_with_no_seat_runs_on_the_owners_config_dir(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")
    set_owner(env, "bob")  # not the first user
    assert env.agent("A-02")["seat_user_id"] is None

    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        opts = env.client().options.env
        await env.mgr.stop_all()
        return opts

    opts = asyncio.run(go())
    assert opts["CLAUDE_CONFIG_DIR"] == "/seats/bob"
    live_seat = env.mgr.known_seats["bob"]
    assert live_seat.user_id == seat.owner(env.conn, "demo")["id"] == "bob"
    audit = env.q("SELECT detail FROM audit_event WHERE action = 'started run'")
    assert '"seat": "bob"' in audit[0]["detail"]


def test_owner_unset_falls_back_to_the_first_user_config_dir(env):
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    add_user(env, "bob", "Bob Other", "/seats/bob")

    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        opts = env.client().options.env
        await env.mgr.stop_all()
        return opts

    assert asyncio.run(go())["CLAUDE_CONFIG_DIR"] == "/seats/ada"


# the product API key ------------------------------------------------------------------------------

def write_auth(env, doc):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"auth": doc}}))


def test_api_key_mode_puts_the_key_in_the_run_env_and_leaks_nowhere(env, monkeypatch, caplog):
    monkeypatch.setenv("MOSHPIT_PRODUCT_KEY", KEY)
    write_auth(env, {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"})
    caplog.set_level(logging.DEBUG)

    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        opts = dict(env.client().options.env)
        await env.mgr.stop_all()
        return opts

    opts = asyncio.run(go())
    assert opts["ANTHROPIC_API_KEY"] == KEY
    seen = [caplog.text]
    db = sqlite3.connect(env.db_path)
    seen.append("\n".join(db.iterdump()))  # every table: run, run_event, audit_event
    db.close()
    seen.append(repr(env.mgr.live) + repr(env.mgr.known_seats) + repr(env.mgr.queue))
    for text in seen:
        assert KEY not in text


def test_seat_mode_adds_no_key(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    write_auth(env, {"mode": "seat"})

    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        opts = dict(env.client().options.env)
        await env.mgr.stop_all()
        return opts

    assert "ANTHROPIC_API_KEY" not in asyncio.run(go())


@pytest.mark.parametrize("doc", ["api_key", {}, {"mode": "api_key"}, {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_NONE"},
                                 {"mode": "other"}])
def test_a_bad_auth_section_fails_the_start_with_a_clear_message(env, monkeypatch, doc):
    monkeypatch.delenv("MOSHPIT_PRODUCT_NONE", raising=False)
    write_auth(env, doc)
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    assert e.value.status == 422 and e.value.code == "AUTH_CONFIG" and "demo.auth" in e.value.message


# the global cap is opt-in -------------------------------------------------------------------------------

def test_no_global_cap_when_the_variable_is_unset(monkeypatch):
    monkeypatch.delenv("MOSHPIT_MAX_AGENTS", raising=False)
    assert _env_cap() is None


def test_global_cap_when_set(monkeypatch):
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "7")
    assert _env_cap() == 7
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "many")
    assert _env_cap() is None


def test_without_a_global_cap_only_the_project_cap_limits(tmp_path, repo, monkeypatch):
    monkeypatch.delenv("MOSHPIT_MAX_AGENTS", raising=False)
    e = Env(tmp_path, repo, monkeypatch)
    try:
        assert e.mgr.global_cap is None
        e.conn.execute("UPDATE project SET max_parallel_agents = 100 WHERE id = 'demo'")
        e.conn.commit()
        entry = e.mgr._entry("demo", "A-02", "A-02.1", "p", None, False, e.agent("A-02"))
        e.mgr.live.update({("x", str(i)): object() for i in range(50)})  # 50 live runs elsewhere
        assert e.mgr._can_start(entry)
        assert e.mgr.overview_queue()["cap"] is None
        e.mgr.global_cap = 50
        assert not e.mgr._can_start(entry)
    finally:
        e.close()


# a broken integrations.yaml refuses the start before any side effect -------------------------------------

BROKEN = "demo: [unclosed\n"


def audits(env, action):
    return env.q("SELECT detail FROM audit_event WHERE action = ?", action)


def test_a_broken_config_leaves_the_task_ready_and_changes_nothing(env):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    tid = env.task()
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_run("demo", "A-05", tid))
    assert e.value.status == 422 and e.value.code == "AUTH_CONFIG"
    assert env.q("SELECT status, worktree_path FROM task WHERE id = ?", tid) == [{"status": "ready", "worktree_path": None}]
    assert env.agent("A-05")["task_id"] is None
    assert env.q("SELECT * FROM run") == []
    assert audits(env, "created worktree") == []


def test_the_dispatcher_leaves_a_task_ready_with_a_wait_reason_on_a_broken_config(ready3):
    f = ready3
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text(BROKEN)
    r = f.ok(f.post("/build/dispatcher/pass"))
    assert r["started"] == [] and r["waiting"] and all("integrations.yaml" in w["reason"] for w in r["waiting"] if "start refused" in w["reason"])
    assert any("start refused" in w["reason"] for w in r["waiting"])
    assert {t["status"] for t in f.get("/tasks").json()["items"]} == {"ready"}


@pytest.mark.parametrize("text", ["- a\n- b\n", "just a string\n", "demo: oops\n", "demo: [1]\n"])
def test_a_wrong_shape_counts_as_broken(env, text):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(text)
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_run("demo", "A-05", env.task()))
    assert e.value.code == "AUTH_CONFIG"


def test_a_missing_file_keeps_the_seat_behaviour(env):
    assert not (env.data / "integrations.yaml").exists()
    asyncio.run(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    assert env.run("A-02.1")["agent_id"] == "A-02"


def test_the_refusal_names_the_file_and_the_fix_and_no_values(env):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text("demo:\n  auth: {mode: api_key, key_env: SECRET_VALUE_XYZ}\n  x: [\n")
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_run("demo", "A-05", env.task()))
    m = e.value.message
    assert "integrations.yaml" in m and m.endswith("Fix integrations.yaml and start again.")
    assert "SECRET_VALUE_XYZ" not in m and str(env.data) not in m


def test_three_refused_starts_write_one_audit_row_and_a_fix_writes_one_more(env):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    tid = env.task()
    for _ in range(3):
        with pytest.raises(RunError):
            asyncio.run(env.mgr.start_run("demo", "A-05", tid))
    assert len(audits(env, "integrations config broken")) == 1
    (env.data / "integrations.yaml").write_text("demo: {}\n")
    with env.mgr._db() as c:
        assert env.mgr.config_error(c, "demo") is None  # a read: no row
        assert audits(env, "integrations config fixed") == []
        env.mgr.auth_for(c, "demo")  # the next start notes the fix
    assert len(audits(env, "integrations config fixed")) == 1
    assert len(audits(env, "integrations config broken")) == 1


def test_many_threads_refusing_starts_at_once_write_exactly_one_broken_row(env, monkeypatch):
    import threading
    import time
    from moshpit import audit
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    real = audit.record

    def slow(*a, **kw):  # widen the window between the check and the remembered state
        time.sleep(0.05)  # noqa: TID251  widens a race window, nothing is asserted about the time
        return real(*a, **kw)
    monkeypatch.setattr(audit, "record", slow)
    gate = threading.Barrier(8)

    def refuse():
        with env.mgr._db() as c:
            gate.wait()
            with pytest.raises(RunError):
                env.mgr.auth_for(c, "demo")
    ts = [threading.Thread(target=refuse) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(audits(env, "integrations config broken")) == 1


def test_a_refused_lead_start_and_a_refused_run_start_at_once_both_get_the_clean_422(env, monkeypatch):
    import threading
    import time
    from moshpit import audit, db
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    real_connect, real_record = db.connect, audit.record

    def short_connect(path, *a, **kw):  # the codebase fixes the busy timeout at 30 s: shorten it for this test
        conn = real_connect(path, *a, **kw)
        conn.execute("PRAGMA busy_timeout = 1500")
        return conn
    monkeypatch.setattr(db, "connect", short_connect)
    in_audit = threading.Event()

    def slow(*a, **kw):  # the run start holds the auth lock here, before its write
        in_audit.set()
        time.sleep(0.5)  # noqa: TID251  holds the auth lock here; nothing is asserted about the time
        return real_record(*a, **kw)
    monkeypatch.setattr(audit, "record", slow)
    tid = env.task()
    out: dict = {}

    def go(name, coro_fn):
        try:
            asyncio.run(coro_fn())
            out[name] = ("ok",)
        except RunError as e:
            out[name] = (e.status, e.code)
        except Exception as e:  # a 500 in the API, "database is locked" when a start stalled past the busy timeout
            out[name] = (type(e).__name__, str(e))
    run = threading.Thread(target=go, args=("run", lambda: env.mgr.start_run("demo", "A-05", tid)))
    run.start()
    assert in_audit.wait(5)
    lead = threading.Thread(target=go, args=("lead", lambda: env.mgr.start_lead("demo")))
    lead.start()
    run.join()
    lead.join()
    for name in ("run", "lead"):
        assert out[name] == (422, "AUTH_CONFIG"), out  # a stall past the 1.5 s busy timeout would be "database is locked"
    assert len(audits(env, "integrations config broken")) == 1


def test_a_successful_start_on_a_never_broken_file_writes_no_fixed_row(env):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text("demo: {}\n")
    with env.mgr._db() as c:
        env.mgr.auth_for(c, "demo")
        env.mgr.auth_for(c, "demo")
    assert audits(env, "integrations config fixed") == []
    assert audits(env, "integrations config broken") == []


def test_a_failed_audit_write_leaves_the_state_so_the_next_refusal_writes_the_row(env, monkeypatch):
    from moshpit import audit
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    real, calls = audit.record, []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **kw)
    monkeypatch.setattr(audit, "record", flaky)
    with env.mgr._db() as c:
        with pytest.raises(sqlite3.OperationalError):
            env.mgr.auth_for(c, "demo")
        assert env.mgr._auth_seen.get("demo") is None  # unchanged: the row is still owed
        with pytest.raises(RunError):
            env.mgr.auth_for(c, "demo")
    assert len(audits(env, "integrations config broken")) == 1


def test_the_project_get_is_read_only_and_a_refused_start_then_writes_the_row(env):
    env.data.mkdir(parents=True, exist_ok=True)
    (env.data / "integrations.yaml").write_text(BROKEN)
    with env.mgr._db() as c:
        assert "integrations.yaml" in env.mgr.config_error(c, "demo")
        assert "integrations.yaml" in env.mgr.config_error(c, "demo")
    assert audits(env, "integrations config broken") == []
    with pytest.raises(RunError):
        asyncio.run(env.mgr.start_run("demo", "A-05", env.task()))
    assert len(audits(env, "integrations config broken")) == 1


def test_config_error_is_a_message_while_the_file_is_broken_and_none_otherwise(env):
    with env.mgr._db() as c:
        assert env.mgr.config_error(c, "demo") is None
        env.data.mkdir(parents=True, exist_ok=True)
        (env.data / "integrations.yaml").write_text(BROKEN)
        assert "integrations.yaml" in env.mgr.config_error(c, "demo")


# the unset agent seat is the owner's seat everywhere ------------------------------------------------------

def test_a_paused_owner_seat_shows_a_wait_reason_for_an_agent_with_no_seat(env):
    from moshpit.flow.dispatcher import Dispatcher
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    set_owner(env, "ada")
    assert env.agent("A-05")["seat_user_id"] is None
    env.mgr.seats["ada"] = {"windows": {}, "fails": 1, "paused_until": env.now + 100}
    why = Dispatcher._seat_block(env.conn, env.mgr, "demo", "A-05")
    assert why and "paused" in why and "ada" in why


def test_the_meter_polls_the_owners_seat_for_an_agent_with_no_seat(env):
    from types import SimpleNamespace
    from moshpit.flow.dispatcher import Dispatcher
    add_user(env, "ada", "Ada Owner", "/seats/ada")
    set_owner(env, "ada")
    env.mgr.known_seats.pop("default")  # the seeded ambient seat is not what the agents' rows point to
    assert env.mgr._meter_seats() == ["ada"]
    polled = []

    async def refresh(key):
        polled.append(key)

    env.mgr.refresh_reading = refresh
    flow = SimpleNamespace(get_mgr=lambda: env.mgr, conn=lambda: env.mgr._db())
    asyncio.run(Dispatcher(flow)._refresh_readings("demo"))
    assert polled == ["ada"]


# a typo in the global cap is not silent -----------------------------------------------------------------

def test_a_non_numeric_cap_logs_one_warning_and_means_no_cap(monkeypatch, caplog):
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "many")
    with caplog.at_level(logging.WARNING):
        assert _env_cap() is None
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "MOSHPIT_MAX_AGENTS" in r.getMessage()]
    assert len(warns) == 1


# custom headers in the CLI's own config -----------------------------------------------------------

HEADERS = "x-team: FAKE-header-value"


def two_runs(env, monkeypatch, config_text, mode="api_key"):
    """Two runs, one after the other, with `config_text` as the CLI's own config file. Returns the database as text."""
    config = env.data.parent / "cli-config"
    config.mkdir()
    if config_text is not None:
        (config / ".claude.json").write_text(config_text)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("MOSHPIT_PRODUCT_KEY", KEY)
    write_auth(env, {"mode": mode, "key_env": "MOSHPIT_PRODUCT_KEY"})

    async def go():
        for agent in ("A-02", "A-03"):
            await env.mgr.start_phase_run("demo", agent, "analyse")
            await env.settle()
        assert len(env.sdk.clients) == 2
        await env.mgr.stop_all()

    asyncio.run(go())
    db = sqlite3.connect(env.db_path)
    text = "\n".join(db.iterdump())
    db.close()
    return text


def test_ignored_custom_headers_are_named_once_and_their_value_never(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    text = two_runs(env, monkeypatch, json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": HEADERS}}))
    assert text.count("ANTHROPIC_CUSTOM_HEADERS") == 1 and caplog.text.count("ANTHROPIC_CUSTOM_HEADERS") == 1
    assert "FAKE-header-value" not in text + caplog.text


@pytest.mark.parametrize("config_text, mode", [
    (None, "api_key"),
    ("{}", "api_key"),
    ('{"env": {"ANTHROPIC_CUSTOM_HEADERS": ""}}', "api_key"),
    ('{"env": ["ANTHROPIC_CUSTOM_HEADERS"]}', "api_key"),
    ('["ANTHROPIC_CUSTOM_HEADERS"]', "api_key"),
    ('{"env": ', "api_key"),
    ("[" * 100_000, "api_key"),
    (json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": HEADERS}}), "seat"),
], ids=["no file", "no env", "empty", "env not an object", "not an object", "not JSON", "too deep", "seat mode"])
def test_no_note_about_custom_headers_otherwise(env, monkeypatch, caplog, config_text, mode):
    assert "ANTHROPIC_CUSTOM_HEADERS" not in two_runs(env, monkeypatch, config_text, mode) + caplog.text
