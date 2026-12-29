import asyncio, json
from functools import partial
from moshpit.flow import discovery
from moshpit.runs.manager import RunError
from tests.test_discovery_send_back import *  # noqa
from tests.test_discovery_send_back import flow, working, keep_a_note, allow_starts, record_sends, lost_rows, rows, PID


def seen(f, word):
    return sorted(r for r, t in f.script.calls if word in t)


def test_p1_paused_dispatch_replays_send_back(flow):
    f = flow
    working(f)
    f.ok(f.post("/build/dispatcher/pause", {"reason": "x"}))
    f.ok(f.post("/discovery/send-back", {"note": "NOTE-ONE"}), 201)
    f.until(lambda: f.sql("SELECT 1 FROM held_step") or f.sql("SELECT 1 FROM audit_event WHERE action='fix note not delivered'"), "refused")
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: seen(f, "NOTE-ONE") == ["analyst", "architect"], "note reaches both after resume", 8)


def test_p2_queued_start_real_manager(flow, monkeypatch):
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "NOTE-TWO")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 0 WHERE id='demo'"); c.commit()
    f.ok(f.post("/discovery/messages", {"text": "Hello"}), 202)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 6 WHERE id='demo'"); c.commit()
    f.c.portal.call(mgr.wake_queue)
    f.until(lambda: seen(f, "Hello") == ["analyst", "architect"], "both ran")
    print("ROWS", [(r["object_id"], r["detail"][-90:]) for r in rows(f, LOST)])
    f.until(lambda: seen(f, "NOTE-TWO") == ["analyst", "architect"], "note reaches both", 8)


def test_p2b_direct_start_real_manager(flow, monkeypatch):
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "NOTE-TWO")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.ok(f.post("/discovery/messages", {"text": "Hello"}), 202)
    f.until(lambda: seen(f, "NOTE-TWO") == ["analyst", "architect"], "note reaches both", 8)


def test_p3_lead_reject_makes_older_stale(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch, "OLD-NOTE")
    sent = allow_starts(f, monkeypatch)
    sends = record_sends(f, monkeypatch)
    s = f.c.app.state.flow
    with s.conn() as c:
        s.discovery_rejected(c, {"id": "AP-1", "project_id": PID, "decider_kind": "lead", "decided_by": "A-lead", "decision_note": "NEW-NOTE"})
        c.commit()
    f.until(lambda: len(sent) == 2, "new note")
    import time; time.sleep(.5)
    assert all("NEW-NOTE" in p for _, p in sent)
    assert not any("OLD-NOTE" in t for _, t in sends), sends


def test_p4_refused_old_send_after_newer_send_back(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch, "OLD-NOTE")
    allow_starts(f, monkeypatch)
    s, mgr = f.c.app.state.flow, f.c.app.state.runs

    async def go():
        ev, inside = asyncio.Event(), asyncio.Event()
        async def slow(pid, run, text, ref=None, *, person=False):
            inside.set(); await ev.wait(); raise RunError(409, "RUN_NOT_ACTIVE", "gone")
        mgr.send_message = slow
        t = asyncio.create_task(s.discovery_message(PID, "hi", "analyst"))
        await inside.wait()
        with s.conn() as c:
            s.send_back_discovery(c, PID, "NEW-NOTE")
        await asyncio.sleep(.3)
        ev.set(); await t
    f.c.portal.call(go)
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "x", "to": "analyst"}), 202)
    assert not any("OLD-NOTE" in t for _, t in sends), sends


def test_p5_other_error_loses_note(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch, "OLD-NOTE")
    allow_starts(f, monkeypatch)
    async def boom(*a, **k):
        raise OSError("pipe")
    monkeypatch.setattr(f.c.app.state.runs, "send_message", boom)
    f.ok(f.post("/discovery/messages", {"text": "x", "to": "analyst"}), 202)
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "x", "to": "analyst"}), 202)
    assert any("OLD-NOTE" in t for _, t in sends)
