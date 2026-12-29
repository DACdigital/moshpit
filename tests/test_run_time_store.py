"""The split of a run is stored when it ends, holds only times and kinds, and older runs are filled from their
records."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta

import pytest

from moshpit import audit, db, run_time_store
from tests.run_env import Env
from tests.test_runs import finish_behavior

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(s):
    return (T0 + timedelta(seconds=s)).isoformat()


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def old_run(env, rid, seconds, events=(), status="finished", reason="completed"):
    env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, exit_reason, started_at, ended_at,"
                     " created_at) VALUES ('demo', ?, ?, 'A-05', 'build', ?, ?, ?, ?, ?)",
                     (rid, rid, status, reason, at(0), None if seconds is None else at(seconds), at(0)))
    for n, (s, kind, payload) in enumerate(events):
        env.conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                         " VALUES ('demo', ?, ?, ?, ?, ?, ?, ?)", (rid, n, f"{rid}-{n}", at(s), kind, db.dumps(payload), at(s)))
    env.conn.commit()


def approval(env, aid, rid, start, end, mode, request="r"):
    env.conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, run_id, request_id, configured_mode, mode,"
                     " status, created_at, decided_at) VALUES ('demo', ?, ?, 'risky', 'x', ?, ?, ?, ?, 'approved', ?, ?)",
                     (aid, aid, rid, request, mode, mode, at(start), at(end)))
    env.conn.commit()


def stored(env, rid):
    return [(r["ended"] - r["started"], r["kind"]) for r in env.q(
        "SELECT * FROM run_time WHERE project_id = 'demo' AND run_id = ? ORDER BY started", rid)]


def test_a_run_is_stored_when_it_ends(env, monkeypatch):
    env.sdk.behavior = finish_behavior()

    async def body():
        run = await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: stored_runs)
        return run["id"]

    stored_runs: list[str] = []
    threads: list[threading.Thread] = []

    def record(c, pid, rid):
        stored_runs.append(rid)
        threads.append(threading.current_thread())

    monkeypatch.setattr(run_time_store, "store", record)
    old_run(env, "warm", 10)  # filled by the reader, not by the end of another run
    rid = asyncio.run(body())
    assert stored_runs == [rid]  # only the run that ended
    assert threads != [threading.main_thread()]  # a long run's split does not stall the server


def test_older_runs_are_filled_with_gates_pauses_and_a_restart(env):
    old_run(env, "gate", 100, [(10, "permission_request", {"request_id": "r"}), (90, "turn_end", {})])
    approval(env, "AP-1", "gate", 10, 50, "human")
    old_run(env, "auto", 30, [(20, "turn_end", {})])
    approval(env, "AP-2", "auto", 0, 20, "auto")
    old_run(env, "cut", 60, [(20, "assistant", {"text": "secret words"})], "interrupted", "interrupted")
    old_run(env, "paused", 100, [(10, "turn_end", {})])
    old_run(env, "live", None, status="running", reason=None)
    for action, s in (("paused dispatch", 40), ("resumed dispatch", 70)):
        audit.record(env.conn, "demo", action, "project", "demo")
        env.conn.execute("DROP TRIGGER IF EXISTS audit_event_no_update")
        env.conn.execute("UPDATE audit_event SET ts = ? WHERE id = (SELECT MAX(id) FROM audit_event)", (at(s),))
    env.conn.commit()

    run_time_store.fill_missing(env.conn, "demo")

    assert stored(env, "gate") == [(10, "thinking"), (40, "wait_person"), (40, "thinking"), (10, "idle")]
    assert stored(env, "auto") == [(20, "thinking"), (10, "idle")]
    assert stored(env, "cut") == [(20, "thinking"), (40, "server_stopped")]
    assert stored(env, "paused") == [(10, "thinking"), (30, "idle"), (30, "crew_paused"), (30, "idle")]
    run_time_store.store(env.conn, "demo", "live")
    assert stored(env, "live") == []


def test_an_escalated_wait_moves_from_the_lead_to_a_person(env):
    old_run(env, "esc", 100, [(0, "permission_request", {"request_id": "r"})])
    approval(env, "AP-1", "esc", 0, 100, "human")
    audit.record(env.conn, "demo", "escalated approval", "approval", "AP-1")
    env.conn.execute("DROP TRIGGER IF EXISTS audit_event_no_update")
    env.conn.execute("UPDATE audit_event SET ts = ? WHERE id = (SELECT MAX(id) FROM audit_event)", (at(30),))
    env.conn.commit()
    run_time_store.fill_missing(env.conn, "demo")
    assert stored(env, "esc") == [(30, "wait_agent"), (70, "wait_person")]


def test_the_stored_split_holds_no_command_file_name_or_text(env):
    old_run(env, "r", 60, [(1, "tool_call", {"id": "a", "name": "Bash", "input": {"command": "pytest secret_file.py"}}),
                           (50, "tool_result", {"id": "a", "summary": "secret words"})])
    run_time_store.fill_missing(env.conn, "demo")
    rows = env.q("SELECT * FROM run_time")
    assert [r["kind"] for r in rows] == ["thinking", "tests", "thinking"]
    assert "secret" not in str(rows)


def test_an_accepted_project_command_counts_as_tests(env):
    env.conn.execute("INSERT INTO project_command (project_id, name, argv, set_by, set_at, created_at)"
                     " VALUES ('demo', 'test', '[\"just\", \"verify\"]', 'x', 't', 't')")
    old_run(env, "r", 30, [(10, "tool_call", {"id": "a", "name": "Bash", "input": {"command": "just verify"}}),
                           (30, "tool_result", {"id": "a", "summary": ""})])
    run_time_store.fill_missing(env.conn, "demo")
    assert stored(env, "r") == [(10, "thinking"), (20, "tests")]


def test_a_failure_while_storing_ends_the_run_and_starts_the_next(env, monkeypatch, capsys):
    env.sdk.behavior = finish_behavior()
    env.conn.execute("UPDATE project SET max_parallel_agents = 1")
    env.conn.commit()

    def broken(c, pid, rid):
        raise ValueError("a bad record")

    monkeypatch.setattr(run_time_store, "store", broken)

    async def body():
        first = await env.mgr.start_run("demo", "A-05", env.task())
        second = await env.mgr.start_run("demo", "A-06", env.task(n=2))
        assert second["state"] == "queued"
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE agent_id = 'A-06' AND status = 'finished'"))
        assert env.run(first["id"])["status"] == "finished"
        said: list[str] = []
        await env.until(lambda: said.append(capsys.readouterr().err) or "time split of A-05.1 not stored" in "".join(said))

    asyncio.run(body())


def test_an_accepted_setup_command_is_not_counted_as_tests(env):
    env.conn.execute("INSERT INTO project_command (project_id, name, argv, set_by, set_at, created_at)"
                     " VALUES ('demo', 'setup', '[\"just\", \"bootstrap\"]', 'x', 't', 't')")
    old_run(env, "r", 30, [(10, "tool_call", {"id": "a", "name": "Bash", "input": {"command": "just bootstrap"}}),
                           (30, "tool_result", {"id": "a", "summary": ""})])
    run_time_store.fill_missing(env.conn, "demo")
    assert stored(env, "r") == [(10, "thinking"), (20, "commands")]


def set_pauses(env, *changes):
    env.conn.execute("DROP TRIGGER IF EXISTS audit_event_no_update")
    for action, s in changes:
        audit.record(env.conn, "demo", action, "project", "demo")
        env.conn.execute("UPDATE audit_event SET ts = ? WHERE id = (SELECT MAX(id) FROM audit_event)", (at(s),))
        env.conn.execute("DROP TRIGGER IF EXISTS audit_event_no_update")
    env.conn.commit()


def test_a_wait_for_the_lead_is_not_a_wait_for_a_person(env):
    old_run(env, "lead", 100, [(10, "permission_request", {"request_id": "r"}), (90, "turn_end", {})])
    approval(env, "AP-3", "lead", 10, 50, "lead")
    run_time_store.fill_missing(env.conn, "demo")
    assert stored(env, "lead") == [(10, "thinking"), (40, "wait_agent"), (40, "thinking"), (10, "idle")]


def test_repeated_pauses_and_resumes_and_a_pause_still_open(env):
    old_run(env, "p", 100, [(5, "turn_end", {})])
    set_pauses(env, ("paused dispatch", 10), ("paused dispatch", 20), ("resumed dispatch", 40),
               ("resumed dispatch", 60), ("paused dispatch", 80))
    run_time_store.fill_missing(env.conn, "demo")
    assert stored(env, "p") == [(5, "thinking"), (5, "idle"), (30, "crew_paused"), (40, "idle"), (20, "crew_paused")]


def test_storing_a_run_again_replaces_its_segments(env):
    old_run(env, "twice", 30, [(20, "turn_end", {})])
    run_time_store.store(env.conn, "demo", "twice")
    run_time_store.store(env.conn, "demo", "twice")
    assert stored(env, "twice") == [(20, "thinking"), (10, "idle")]


def test_filling_leaves_the_runs_that_have_segments(env, monkeypatch):
    old_run(env, "had", 30, [(20, "turn_end", {})])
    run_time_store.store(env.conn, "demo", "had")
    old_run(env, "new", 30, [(20, "turn_end", {})])
    seen: list[str] = []
    monkeypatch.setattr(run_time_store, "store", lambda c, pid, rid: seen.append(rid))
    run_time_store.fill_missing(env.conn, "demo")
    assert seen == ["new"]


def test_a_recorded_gap_is_taken_out_of_the_runs_it_touches(env):
    for rid in ("slept", "over"):
        old_run(env, rid, 1000 if rid == "slept" else 100, [(50, "turn_end", {})])
        run_time_store.store(env.conn, "demo", rid)
    run_time_store.record_gap(env.conn, (T0 + timedelta(seconds=200)).timestamp(),
                              (T0 + timedelta(seconds=900)).timestamp())
    assert stored(env, "slept") == [(50, "thinking"), (150, "idle"), (100, "idle")]
    assert stored(env, "over") == [(50, "thinking"), (50, "idle")]
    assert [(r["started"], r["ended"]) for r in env.q("SELECT started, ended FROM server_gap")] == [(at(200), at(900))]


def test_a_run_that_ended_before_a_gap_stays_as_stored(env):
    old_run(env, "before", 100, [(50, "turn_end", {})])
    run_time_store.store(env.conn, "demo", "before")
    env.conn.execute("UPDATE run_time SET kind = 'tests' WHERE run_id = 'before'")  # a new split would undo this
    env.conn.commit()
    run_time_store.record_gap(env.conn, (T0 + timedelta(seconds=200)).timestamp(),
                              (T0 + timedelta(seconds=900)).timestamp())
    assert {kind for _, kind in stored(env, "before")} == {"tests"}
