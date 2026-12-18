"""After a restart the API shows no stale live state, and the last readings survive with their age."""

import contextlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from moshpit import db, seat as seat_rule
from moshpit.api import create_app

P = "/v1/projects/demo"


def ago(minutes: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


@pytest.fixture
def started(tmp_path, repo):
    """A project made through one app; `restart(rows)` writes crash leftovers, then starts a fresh app on the same DB."""
    path = tmp_path / "restart.db"
    first = TestClient(create_app(path))  # no lifespan: only the routes and the startup recovery are under test
    assert first.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    tid = first.post(f"{P}/tasks", json={"title": "Add add()"}).json()["id"]
    conn = db.connect(path)

    def run_row(rid, agent, status, **cols):
        cols = {"project_id": "demo", "id": rid, "uid": f"u-{rid}", "agent_id": agent, "mode": "build",
                "status": status, "started_at": ago(60), "created_at": ago(60), **cols}
        conn.execute(f"INSERT INTO run ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(cols.values()))

    def event(rid, seq, kind, ts, payload):
        conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                     " VALUES ('demo', ?, ?, ?, ?, ?, ?, ?)", (rid, seq, f"e-{rid}-{seq}", ts, kind, json.dumps(payload), ts))

    @contextlib.contextmanager
    def restart():
        conn.commit()
        c = TestClient(create_app(path))
        c.seat = seat_rule.key(conn, "demo", None)
        yield c

    conn.run_row, conn.event, conn.restart = run_row, event, restart  # type: ignore[attr-defined]
    yield conn
    conn.close()


def agent_of(client, aid):
    return next(a for a in client.get(f"{P}/agents").json()["items"] if a["id"] == aid)


def test_agents_without_a_live_run_are_not_shown_running(started):
    conn = started
    ids = [r[0] for r in conn.execute("SELECT id FROM agent WHERE project_id = 'demo' ORDER BY id LIMIT 3")]
    busy, queued, finished = ids
    tid = conn.execute("SELECT id FROM task WHERE project_id = 'demo'").fetchone()[0]
    conn.execute("UPDATE task SET status = 'building', agent_id = ? WHERE project_id = 'demo' AND id = ?", (busy, tid))
    conn.execute("UPDATE agent SET status = 'running', task_id = ? WHERE project_id = 'demo' AND id = ?", (tid, busy))
    conn.run_row(f"{busy}.1", busy, "running")
    conn.execute("UPDATE agent SET status = 'starting', step = 'queued' WHERE project_id = 'demo' AND id = ?", (queued,))
    conn.execute("UPDATE agent SET status = 'waiting', step = 'idle' WHERE project_id = 'demo' AND id = ?", (finished,))
    conn.run_row(f"{finished}.1", finished, "finished", ended_at=ago(30), exit_reason="completed")
    with conn.restart() as c:
        a = agent_of(c, busy)
        assert a["status"] == "paused" and "interrupted" in a["step"]  # a run was cut by the restart: say so
        assert c.get(f"{P}/runs/{busy}.1").json()["status"] == "interrupted"
        # the task is not moved: it stays building for the lead to decide
        task = next(t for t in c.get(f"{P}/tasks").json()["items"] if t["id"] == tid)
        assert task["status"] == "building"
        # no run is live for these two: neither shows starting nor waiting
        assert agent_of(c, queued)["status"] == "done" and agent_of(c, queued)["step"] is None
        assert agent_of(c, finished)["status"] == "done"


def test_last_context_reading_survives_with_its_age(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.run_row(f"{agent}.1", agent, "running", context_used=0.82, context_tokens=328_000, context_window=400_000,
                 context_peak=0.9, context_peak_tokens=360_000, context_peak_window=400_000)
    conn.event(f"{agent}.1", 1, "turn_end", ago(40), {"context": {"fraction": 0.5}})
    conn.event(f"{agent}.1", 2, "turn_end", ago(12), {"context": {"fraction": 0.82}})
    conn.event(f"{agent}.1", 3, "assistant", ago(1), {"text": "later, no reading"})
    with conn.restart() as c:
        run = c.get(f"{P}/runs/{agent}.1").json()
        assert run["context_label"] == "82% (328k of 400k)" and run["context_peak_label"].startswith("90%")
        assert run["status"] == "interrupted"
        assert 12 * 60 - 5 <= run["context_age_s"] <= 12 * 60 + 30  # the last reading, not the last event
        listed = next(r for r in c.get(f"{P}/runs").json()["items"] if r["id"] == f"{agent}.1")
        assert 12 * 60 - 5 <= listed["context_age_s"] <= 12 * 60 + 30


def test_a_run_with_no_reading_has_no_age(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.run_row(f"{agent}.1", agent, "finished", ended_at=ago(5))
    with conn.restart() as c:
        assert c.get(f"{P}/runs/{agent}.1").json()["context_age_s"] is None


WINDOWS = {"five_hour": {"utilization": 0.95, "resets_at": 4_000_000_000, "status": "allowed"},
           "seven_day": {"utilization": 0.4, "resets_at": 4_000_000_000, "status": "allowed"}}


def seed_rate_limit(conn, minutes):
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.run_row(f"{agent}.1", agent, "finished", ended_at=ago(5))
    conn.event(f"{agent}.1", 1, "rate_limit", ago(minutes + 30), {"status": "allowed", "windows": {}})
    conn.event(f"{agent}.1", 2, "rate_limit", ago(minutes), {"status": "allowed", "utilization": 0.95, "windows": WINDOWS})
    conn.event(f"{agent}.1", 3, "rate_limit", ago(1), {"status": "paused", "resets_at": 4_000_000_000})  # no windows


def test_meter_reading_survives_a_restart_with_its_age(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        seats = c.get("/v1/usage/meter").json()["seats"]
        s = next(x for x in seats if x["seat"] == c.seat)
        assert s["five_hour"]["utilization"] == 0.95 and s["seven_day"]["utilization"] == 0.4
        assert 20 * 60 - 5 <= s["age_s"] <= 20 * 60 + 30
        assert s["restored"] is True  # the stale flag follows the rule: see the two tests below


def test_a_restored_reading_does_not_pause_or_unpause_anything(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        mgr = c.app.state.runs
        assert mgr.utilization(c.seat) == 0.0 and not mgr.seat_paused(c.seat)  # 95% from before the restart: not live
        assert mgr.reading(c.seat) == {"age_s": None, "stale": True}  # the dispatcher still waits for a fresh one
        mgr.seats[c.seat]["paused_until"] = None
        fresh = {"five_hour": {"utilization": 0.1, "resets_at": 4_000_000_000, "status": "allowed"}}
        mgr.seats[c.seat]["windows"] = fresh
        mgr.seats[c.seat]["read_at"] = mgr._clock()
        s = next(x for x in c.get("/v1/usage/meter").json()["seats"] if x["seat"] == c.seat)
        assert s["five_hour"]["utilization"] == 0.1 and not s.get("restored")  # a fresh reading replaces it


def test_a_restored_seat_is_not_stale_when_metering_is_off(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        assert not c.app.state.runs.metering  # no polling in the test app
        s = next(x for x in c.get("/v1/usage/meter").json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True and s["five_hour"]["utilization"] == 0.95  # the age is still shown
        assert s["stale"] is False  # the stale rule is off, as for a live seat


def test_a_restored_seat_is_stale_when_the_rule_is_on(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        mgr = c.app.state.runs
        mgr.poll_on_start = True
        mgr.adapter.usage = lambda *a, **k: None  # type: ignore[attr-defined]
        assert mgr.stale_rule
        s = next(x for x in c.get("/v1/usage/meter").json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True and s["stale"] is True


def test_a_queued_run_has_a_null_context_age(started):
    with started.restart() as c:
        mgr = c.app.state.runs
        mgr.queued = lambda pid=None: [{"project_id": "demo", "run_id": "A-01.9", "agent_id": "A-01", "position": 1}]  # type: ignore[method-assign]
        item = next(r for r in c.get(f"{P}/runs").json()["items"] if r["id"] == "A-01.9")
        assert "context_age_s" in item and item["context_age_s"] is None


def test_a_live_run_has_a_null_context_age(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.run_row(f"{agent}.1", agent, "finished", ended_at=ago(5))
    conn.event(f"{agent}.1", 1, "turn_end", ago(12), {"context": {"fraction": 0.5}})
    with conn.restart() as c:
        assert c.get(f"{P}/runs/{agent}.1").json()["context_age_s"] is not None
        c.app.state.runs.run_state = lambda pid, rid: "running"  # type: ignore[method-assign]
        assert c.get(f"{P}/runs/{agent}.1").json()["context_age_s"] is None
        listed = next(r for r in c.get(f"{P}/runs").json()["items"] if r["id"] == f"{agent}.1")
        assert listed["context_age_s"] is None


def snapshot(conn):
    return ([tuple(r) for r in conn.execute("SELECT id, status, step FROM agent ORDER BY project_id, id")],
            [tuple(r) for r in conn.execute("SELECT id, status, exit_reason FROM run ORDER BY project_id, id")],
            [tuple(r) for r in conn.execute("SELECT id, status FROM task ORDER BY project_id, id")])


def test_recover_twice_gives_the_same_result(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (agent,))
    conn.run_row(f"{agent}.1", agent, "running")
    with conn.restart() as c:
        c.app.state.runs.recover()
        first = snapshot(conn)
        c.app.state.runs.recover()
        assert snapshot(conn) == first
        assert agent_of(c, agent)["status"] == "paused"


def test_stuck_and_paused_agents_are_left_alone(started):
    conn = started
    stuck, paused = [r[0] for r in conn.execute("SELECT id FROM agent WHERE project_id = 'demo' ORDER BY id LIMIT 2")]
    conn.execute("UPDATE agent SET status = 'stuck', step = 'needs a human' WHERE project_id = 'demo' AND id = ?", (stuck,))
    conn.execute("UPDATE agent SET status = 'paused', step = 'by hand' WHERE project_id = 'demo' AND id = ?", (paused,))
    conn.run_row(f"{stuck}.1", stuck, "finished", ended_at=ago(5))
    with conn.restart() as c:
        assert (agent_of(c, stuck)["status"], agent_of(c, stuck)["step"]) == ("stuck", "needs a human")
        assert (agent_of(c, paused)["status"], agent_of(c, paused)["step"]) == ("paused", "by hand")


def test_a_running_agent_whose_latest_run_failed_becomes_failed(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (agent,))
    conn.run_row(f"{agent}.1", agent, "finished", started_at=ago(90), ended_at=ago(80))
    conn.run_row(f"{agent}.2", agent, "failed", started_at=ago(30), ended_at=ago(20), exit_reason="error")
    with conn.restart() as c:
        a = agent_of(c, agent)
        assert a["status"] == "failed" and a["step"] is None


def leftovers(conn):
    """Two agents that were running and a running run: what a crash leaves."""
    a1, a2 = [r[0] for r in conn.execute("SELECT id FROM agent WHERE project_id = 'demo' ORDER BY id LIMIT 2")]
    for a in (a1, a2):
        conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (a,))
    conn.run_row(f"{a1}.1", a1, "running")
    conn.commit()
    return a1, a2


def test_an_error_in_recover_changes_nothing_and_a_retry_works(started, monkeypatch):
    conn = started
    a1, a2 = leftovers(conn)
    with started.restart() as c:  # a clean start first, then the same leftovers again and a crash inside recover
        conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo'")
        conn.execute("UPDATE run SET status = 'running', exit_reason = NULL, ended_at = NULL WHERE project_id = 'demo'")
        conn.commit()
        before = snapshot(conn)
        monkeypatch.setattr(db, "now", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            c.app.state.runs.recover()
        monkeypatch.undo()
        assert snapshot(conn) == before  # rolled back: no half-recovered state
        c.app.state.runs.recover()
        assert agent_of(c, a1)["status"] == "paused" and agent_of(c, a2)["status"] == "done"


def test_recover_waits_for_a_concurrent_writer(started):
    import threading
    import time
    conn = started
    with started.restart() as c:
        a1, _ = leftovers(conn)
        db.begin_write(conn)  # another writer holds the lock
        threading.Timer(0.4, conn.commit).start()
        t0 = time.monotonic()
        c.app.state.runs.recover()
        assert time.monotonic() - t0 >= 0.3  # it waited, it did not read around the writer
        assert agent_of(c, a1)["status"] == "paused"


def test_an_error_while_restoring_readings_keeps_the_recovered_state(started, monkeypatch):
    conn = started
    with started.restart() as c:
        a1, a2 = leftovers(conn)
        mgr = c.app.state.runs

        def boom(_c):
            raise RuntimeError("boom")
        monkeypatch.setattr(mgr, "_restore_readings", boom)
        with pytest.raises(RuntimeError):
            mgr.recover()
        monkeypatch.undo()
        assert agent_of(c, a1)["status"] == "paused" and agent_of(c, a2)["status"] == "done"  # already committed

