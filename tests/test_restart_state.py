"""After a restart the API shows no stale live state, and the last readings survive with their age."""

import contextlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    path = tmp_path / "db" / "restart.db"
    first = TestClient(create_app(path))  # no lifespan: only the routes and the startup recovery are under test
    assert first.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    first.post(f"{P}/tasks", json={"title": "Add add()"})  # creates the task the tests below query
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


def rule_on(mgr):
    """Metering on with the stale rule on, as a polled live app."""
    mgr.poll_on_start = True
    mgr.adapter.usage = lambda *a, **k: None  # type: ignore[attr-defined]
    assert mgr.stale_rule


def seed_rate_limit(conn, minutes):
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.run_row(f"{agent}.1", agent, "finished", ended_at=ago(5))
    conn.event(f"{agent}.1", 1, "rate_limit", ago(minutes + 30), {"status": "allowed", "windows": {}})
    conn.event(f"{agent}.1", 2, "rate_limit", ago(minutes), {"status": "allowed", "utilization": 0.95, "windows": WINDOWS})
    conn.event(f"{agent}.1", 3, "rate_limit", ago(1), {"status": "paused", "resets_at": 4_000_000_000})  # no windows


def test_meter_reading_survives_a_restart_with_its_age(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        rule_on(c.app.state.runs)
        seats = c.get("/v1/usage/meter").json()["seats"]
        s = next(x for x in seats if x["seat"] == c.seat)
        assert s["five_hour"]["utilization"] == 0.95 and s["seven_day"]["utilization"] == 0.4
        assert 20 * 60 - 5 <= s["age_s"] <= 20 * 60 + 30
        assert s["restored"] is True  # the stale flag follows the rule: see the tests below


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


def test_a_restored_seat_is_not_listed_when_metering_is_off(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        mgr = c.app.state.runs
        assert not mgr.metering  # no polling in the test app: nothing marks the old reading as old
        assert all(x["seat"] != c.seat for x in c.get("/v1/usage/meter").json()["seats"])
        assert mgr.seats[c.seat]["last_seen"]["windows"] == WINDOWS  # kept, only not shown


def test_a_restored_seat_is_not_listed_when_metering_is_on_but_the_stale_rule_is_off(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        mgr = c.app.state.runs
        rule_on(mgr)
        mgr.stale_s = 0
        assert mgr.metering and not mgr.stale_rule
        assert all(x["seat"] != c.seat for x in c.get("/v1/usage/meter").json()["seats"])
        mgr.stale_s = 300  # the rule comes back: the same reading is listed, stale
        s = next(x for x in c.get("/v1/usage/meter").json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True and s["stale"] is True


def test_a_restored_seat_is_stale_when_the_rule_is_on(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        rule_on(c.app.state.runs)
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


def two_running_runs(conn):
    """Two agents, each with a running run: what a crash leaves."""
    a1, a2 = [r[0] for r in conn.execute("SELECT id FROM agent WHERE project_id = 'demo' ORDER BY id LIMIT 2")]
    for a in (a1, a2):
        conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (a,))
        conn.run_row(f"{a}.1", a, "running")
    conn.commit()
    return a1, a2


def run_states(conn):
    return [tuple(r) for r in conn.execute("SELECT id, status, exit_reason FROM run ORDER BY id")]


def test_an_error_after_the_first_write_rolls_it_back_and_a_retry_works(started, monkeypatch):
    conn = started
    with started.restart() as c:
        a1, a2 = two_running_runs(conn)
        real, calls = db.now, []

        def now():
            calls.append(1)
            if len(calls) == 2:  # the second run's update: the first run is already written
                raise RuntimeError("boom")
            return real()
        monkeypatch.setattr(db, "now", now)
        with pytest.raises(RuntimeError):
            c.app.state.runs.recover()
        assert len(calls) == 2
        monkeypatch.undo()
        assert [s for _, s, _ in run_states(conn)] == ["running", "running"]  # run 1 is not left interrupted
        assert agent_of(c, a1)["status"] == "running" and agent_of(c, a2)["status"] == "running"
        c.app.state.runs.recover()  # the retry
        assert [s for _, s, _ in run_states(conn)] == ["interrupted", "interrupted"]
        assert agent_of(c, a1)["status"] == "paused" and agent_of(c, a2)["status"] == "paused"


def test_a_writer_between_the_select_and_the_update_is_not_overwritten(started, monkeypatch):
    """Another writer finishes both runs after recover read them. With the write lock taken first it waits for
    recover and the runs end finished. Without the lock recover would turn them back into interrupted."""
    import threading
    conn = started
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    with started.restart() as c:
        two_running_runs(conn)
        real, calls = db.now, []

        def other_writer():
            w = db.connect(path)
            try:
                db.begin_write(w)  # waits while recover holds the lock
                w.execute("UPDATE run SET status = 'finished', exit_reason = 'completed'")  # the only two runs
                w.commit()
            finally:
                w.close()
        t = threading.Thread(target=other_writer)

        def now():
            calls.append(1)
            if len(calls) == 1:  # recover has its list of running runs and is about to write
                t.start()
                t.join(0.5)  # a free writer is done well before this; a blocked one is not
            return real()
        monkeypatch.setattr(db, "now", now)
        c.app.state.runs.recover()
        t.join(10)
        assert not t.is_alive()
        assert [(s, e) for _, s, e in run_states(conn)] == [("finished", "completed")] * 2


def test_an_error_while_restoring_readings_keeps_the_recovered_state(started, monkeypatch):
    conn = started
    with started.restart() as c:
        a1, a2 = two_running_runs(conn)
        mgr = c.app.state.runs

        def boom(_c):
            raise RuntimeError("boom")
        monkeypatch.setattr(mgr, "_restore_readings", boom)
        mgr.recover()  # display-only: an error here is logged, not raised
        monkeypatch.undo()
        assert agent_of(c, a1)["status"] == "paused" and agent_of(c, a2)["status"] == "paused"  # committed before


def raw_rate_limit(conn, rid, seq, text):
    conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                 " VALUES ('demo', ?, ?, ?, ?, 'rate_limit', ?, ?)", (rid, seq, f"raw-{rid}-{seq}", ago(2), text, ago(2)))


def test_a_malformed_rate_limit_payload_does_not_stop_startup(started, caplog):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (agent,))
    conn.run_row(f"{agent}.1", agent, "running", started_at=ago(60))
    conn.event(f"{agent}.1", 1, "rate_limit", ago(20), {"status": "allowed", "windows": WINDOWS})
    conn.run_row(f"{agent}.2", agent, "finished", started_at=ago(10), ended_at=ago(5))  # newer, with a broken event
    raw_rate_limit(conn, f"{agent}.2", 1, "{not json")
    with conn.restart() as c:  # create_app did not raise
        rule_on(c.app.state.runs)
        assert agent_of(c, agent)["status"] == "paused"  # the recovered state is kept
        assert c.get(f"{P}/runs/{agent}.1").json()["status"] == "interrupted"
        resp = c.get("/v1/usage/meter")
        assert resp.status_code == 200
        s = next(x for x in resp.json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True and s["five_hour"]["utilization"] == 0.95  # the older good run still restored
        assert any("unreadable" in r.message and "OperationalError" in r.message for r in caplog.records)


@pytest.mark.parametrize("windows", ["oops", ["x"], 5, {"five_hour": "oops"}])
def test_windows_that_are_not_a_dict_of_dicts_are_not_restored(started, windows):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = ?", (agent,))
    conn.run_row(f"{agent}.0", agent, "finished", started_at=ago(90), ended_at=ago(80))  # older run, good reading
    conn.event(f"{agent}.0", 1, "rate_limit", ago(85), {"status": "allowed", "windows": WINDOWS})
    conn.run_row(f"{agent}.1", agent, "running", started_at=ago(60))  # newer run, bad windows
    conn.event(f"{agent}.1", 1, "rate_limit", ago(20), {"status": "allowed", "windows": windows})
    with conn.restart() as c:
        rule_on(c.app.state.runs)
        assert agent_of(c, agent)["status"] == "paused"
        resp = c.get("/v1/usage/meter")  # no AttributeError on the way out
        assert resp.status_code == 200
        s = next(x for x in resp.json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True and s["five_hour"]["utilization"] == 0.95  # the bad one is skipped, the older good one kept


@pytest.mark.parametrize("status", ["starting", "waiting", "running"])
def test_an_agent_whose_latest_run_failed_becomes_failed(started, status):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = ?, step = 'x' WHERE project_id = 'demo' AND id = ?", (status, agent))
    conn.run_row(f"{agent}.1", agent, "finished", started_at=ago(90), ended_at=ago(80))
    conn.run_row(f"{agent}.2", agent, "failed", started_at=ago(30), ended_at=ago(20), exit_reason="error")
    with conn.restart() as c:
        a = agent_of(c, agent)
        assert a["status"] == "failed" and a["step"] is None


def test_a_restored_reading_never_replaces_a_fresher_one(started):
    seed_rate_limit(started, minutes=20)
    with started.restart() as c:
        mgr = c.app.state.runs
        assert mgr.seats[c.seat]["last_seen"]["windows"] == WINDOWS  # control: startup did restore the reading
        fresh = {"five_hour": {"utilization": 0.1, "resets_at": 4_000_000_000, "status": "allowed"}}
        mgr.seats[c.seat] = {"windows": fresh, "read_at": mgr._clock()}
        mgr.recover()
        assert mgr.seats[c.seat]["windows"] == fresh and "last_seen" not in mgr.seats[c.seat]


def test_recover_restores_another_seat_and_leaves_a_live_seat_alone(started):
    conn = started
    a_agent, b_agent = [r[0] for r in conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 2")]
    conn.execute("INSERT INTO user (id, uid, name, created_at) VALUES ('ann', 'uid-ann', 'Ann', '2000-01-01')")
    conn.execute("INSERT INTO user (id, uid, name, created_at) VALUES ('bob', 'uid-bob', 'Bob', '2001-01-01')")
    conn.execute("UPDATE agent SET seat_user_id = 'bob' WHERE project_id = 'demo' AND id = ?", (b_agent,))
    older = {"five_hour": {"utilization": 0.3, "resets_at": 4_000_000_000, "status": "allowed"}}
    conn.run_row(f"{a_agent}.1", a_agent, "finished", started_at=ago(10), ended_at=ago(5))  # newest: walked first
    conn.event(f"{a_agent}.1", 1, "rate_limit", ago(30), {"status": "allowed", "windows": older})
    conn.run_row(f"{b_agent}.1", b_agent, "finished", started_at=ago(50), ended_at=ago(45))
    conn.event(f"{b_agent}.1", 1, "rate_limit", ago(20), {"status": "allowed", "windows": WINDOWS})
    with conn.restart() as c:
        mgr = c.app.state.runs
        assert c.seat == "ann" and set(mgr.seats) == {"ann", "bob"}  # control: startup restored both
        fresh = {"five_hour": {"utilization": 0.1, "resets_at": 4_000_000_000, "status": "allowed"}}
        live = {"windows": fresh, "read_at": mgr._clock()}
        mgr.seats[c.seat] = live
        del mgr.seats["bob"]  # only B is missing, so the walk goes on past A's runs
        mgr.recover()
        assert mgr.seats[c.seat] is live and mgr.seats[c.seat]["windows"] == fresh
        assert "last_seen" not in mgr.seats[c.seat]
        assert mgr.seats["bob"]["last_seen"]["windows"] == WINDOWS


def test_the_seat_is_looked_up_once_per_project_and_agent_seat(started, monkeypatch):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    for i in range(1, 6):
        conn.run_row(f"{agent}.{i}", agent, "finished", started_at=ago(60 - i), ended_at=ago(5))
    with conn.restart() as c:
        calls, real = [], seat_rule.key
        monkeypatch.setattr(seat_rule, "key", lambda *a: (calls.append(a), real(*a))[1])
        c.app.state.runs._restore_readings(conn)
        assert len(calls) == 1  # five runs, one agent: project.yaml is read once


def huge_project_yaml(conn):
    repo = conn.execute("SELECT repo_path FROM project WHERE id = 'demo'").fetchone()[0]
    cfg = Path(repo) / ".moshpit" / "project.yaml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text("seat_owner: someone\n")
    assert seat_rule.owner(conn, "demo")["id"] == "someone"  # under the cap: read
    cfg.write_text("seat_owner: someone\n# " + "x" * 1_200_000 + "\n")


def test_a_huge_project_yaml_is_refused_on_the_live_paths(started):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    huge_project_yaml(conn)
    with pytest.raises(seat_rule.SeatConfigError, match="^project.yaml is over 1000000 bytes$"):
        seat_rule.owner(conn, "demo", strict=True)
    refusal = seat_rule.mismatch(conn, "demo", agent)  # what the dispatcher shows and the start route refuses with
    assert refusal == "project.yaml is over 1000000 bytes"
    with conn.restart() as c:
        task = conn.execute("SELECT id FROM task WHERE project_id = 'demo'").fetchone()[0]
        resp = c.post(f"{P}/runs", json={"agent_id": agent, "task_id": task})
        assert resp.status_code == 409 and "project.yaml is over 1000000 bytes" in resp.text
        assert str(Path(conn.execute("SELECT repo_path FROM project").fetchone()[0])) not in resp.text  # bare name only


def test_a_huge_project_yaml_counts_as_unset_for_display_and_restore(started):
    seed_rate_limit(started, minutes=20)
    huge_project_yaml(started)
    assert seat_rule.owner(started, "demo")["id"] != "someone"  # display: unset, no error
    with started.restart() as c:
        rule_on(c.app.state.runs)
        s = next(x for x in c.get("/v1/usage/meter").json()["seats"] if x["seat"] == c.seat)
        assert s["restored"] is True  # restored for the first user's seat, not for "someone"
        assert all(x["seat"] != "someone" for x in c.get("/v1/usage/meter").json()["seats"])


@pytest.mark.parametrize("status", ["starting", "waiting"])
def test_an_agent_whose_latest_run_is_interrupted_becomes_paused(started, status):
    conn = started
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()[0]
    conn.execute("UPDATE agent SET status = ?, step = 'x' WHERE project_id = 'demo' AND id = ?", (status, agent))
    conn.run_row(f"{agent}.1", agent, "finished", started_at=ago(90), ended_at=ago(80))
    conn.run_row(f"{agent}.2", agent, "interrupted", started_at=ago(30), ended_at=ago(20), exit_reason="interrupted")
    with conn.restart() as c:
        a = agent_of(c, agent)
        assert a["status"] == "paused" and a["step"] == "interrupted by restart"

