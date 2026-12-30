"""A newer send-back always wins, however late the older one ends: the claim and the notice both judge staleness
from when the notice was made, and a held notice checks for newer events before it replays. A run that ends
without the adapter ever starting keeps its note again; a run that started and crashed does not.

The kept-note mechanism itself is tested in test_discovery_send_back.py; the helpers it needs are copied here so
this file runs alone.

Real app, fake SDK client.
"""

import asyncio
import json
import threading

import pytest

from moshpit.flow import discovery
from moshpit.runs.manager import RunError
from tests.flow_env import make_api

PID = "demo"
LOST = "fix note not delivered"  # the one action discovery.lost_notes reads: the stage line names the role from it
DELIVERED = "fix note delivered"
DROPPED = "fix note dropped"


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def working(f):
    """Discovery is working and nothing runs: a send back is accepted and both roles owe a note."""
    s = f.c.app.state.flow
    with s.conn() as c:
        discovery.set_state(c, s.project(c, PID), stage="working")


def refuse_starts(f, monkeypatch, *, all_starts=False):
    """`start_phase_run` refuses the first start (`all_starts`: every start) and lets the rest through. The refusal
    is a plain refusal, not a pause or a stop: a kept row is written for it. Returns [(role, prompt)] of the starts
    moshpit was allowed to make, in order."""
    mgr, calls, sent = f.c.app.state.runs, [], []
    roles = {r["id"]: r["role_id"] for r in f.sql("SELECT id, role_id FROM agent WHERE project_id = ?", PID)}

    async def start_run(pid, agent_id, prompt, **kw):
        calls.append(agent_id)
        if all_starts or len(calls) == 1:  # the first start is refused, whatever comes after it
            raise RunError(409, "START_REFUSED", "stopped by you")
        sent.append((roles[agent_id], prompt))
        return {"id": f"r-{len(sent)}"}

    monkeypatch.setattr(mgr, "start_phase_run", start_run)
    return sent


def lost_rows(f):
    return [r["object_id"] for r in f.sql("SELECT object_id FROM audit_event WHERE action = ? ORDER BY rowid", LOST)]


def rows(f, action):
    return f.sql("SELECT object_id, detail FROM audit_event WHERE action = ? ORDER BY rowid", action)


def lost_now(f):
    s = f.c.app.state.flow
    with s.conn() as c:
        return discovery.lost_notes(c, PID)


def keep_a_note(f, monkeypatch, note="Cut the scope"):
    """Discovery is working and every start is refused: the send-back note cannot go out, so it is kept per role."""
    working(f)
    refuse_starts(f, monkeypatch, all_starts=True)
    f.ok(f.post("/discovery/send-back", {"note": note}), 201)
    f.until(lambda: len(lost_rows(f)) == 2 or None, "a row for every role", 8)
    assert lost_rows(f) == ["analyst", "architect"]


def seen(f, word):
    """Roles whose start prompt or delivered message carries `word`: every adapter invocation, so a note that went
    out twice shows up twice."""
    return sorted(r for r, t in f.script.calls if word in t)


async def quiet(client, text, tools):
    pass


def test_an_old_notice_that_fails_late_does_not_bury_a_newer_one(flow, monkeypatch):
    """Round 2, finding 1: the old send-back is still retrying when the newer one arrives; the newer notice is
    refused and kept first, the old notice fails late and its row is written last. The claim picks by when the
    notice was made, not by row order: the newer note rides, the older one never goes out."""
    f = flow
    working(f)
    s = f.c.app.state.flow
    real = s._deliver
    gate = threading.Event()  # the test thread sets it; the notice task waits on a worker thread

    async def blocked(pid, role, text, **kw):
        if "N-OLD" in text:
            await asyncio.to_thread(gate.wait)  # the old notice is still in flight while the newer one arrives
        raise RunError(409, "RUN_NOT_ACTIVE", "gone")

    monkeypatch.setattr(s, "_deliver", blocked)
    try:
        f.ok(f.post("/discovery/send-back", {"note": "N-OLD"}), 201)
        f.ok(f.post("/discovery/send-back", {"note": "N-NEW"}), 201)
        f.until(lambda: len(lost_rows(f)) == 2 or None, "the newer notice was refused and kept", 8)
        gate.set()
        f.until(lambda: len(lost_rows(f)) == 4 or None, "the old notice failed late and was kept last", 8)
        monkeypatch.setattr(s, "_deliver", real)
        f.script.on["analyst"] = quiet
        f.script.on["architect"] = quiet
        f.ok(f.post("/discovery/messages", {"text": "Hi"}), 202)
        f.until(lambda: seen(f, "Hi") == ["analyst", "architect"], "both roles start", 8)
        assert seen(f, "N-NEW") == ["analyst", "architect"]  # the newer note rides
        assert seen(f, "N-OLD") == []  # the older one, however late it failed, never goes out
        assert lost_now(f) == set()
    finally:
        gate.set()  # a failed wait must not leave the blocked task holding the fixture open


def test_an_old_notice_kept_alone_is_dropped_when_a_newer_send_back_went_out(flow, monkeypatch):
    """Round 2, finding 1, the claim side: the newer notice goes out with its own start and leaves no kept row; the
    older one fails late and is kept alone. Staleness is judged from the notice's own creation, so the claim sees
    the newer send-back and drops the old row instead of riding it."""
    f = flow
    working(f)
    s = f.c.app.state.flow
    real = s._deliver
    gate = threading.Event()

    async def blocked(pid, role, text, **kw):
        if "N-OLD" in text:
            await asyncio.to_thread(gate.wait)  # the old notice is still in flight while the newer one goes out
            raise RunError(409, "RUN_NOT_ACTIVE", "gone")
        return {"id": "fake-run"}  # the newer notice rides its own start: no kept row for it

    monkeypatch.setattr(s, "_deliver", blocked)
    f.ok(f.post("/discovery/send-back", {"note": "N-OLD"}), 201)
    f.ok(f.post("/discovery/send-back", {"note": "N-NEW"}), 201)
    gate.set()
    f.until(lambda: len(lost_rows(f)) == 2 or None, "the old notice failed late and was kept alone", 8)
    monkeypatch.setattr(s, "_deliver", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/discovery/messages", {"text": "Hi"}), 202)
    f.until(lambda: seen(f, "Hi") == ["analyst", "architect"], "both roles start", 8)
    f.until(lambda: len(rows(f, DROPPED)) == 2 or None, "the old rows dropped at the claim", 8)
    assert all("sent back" in json.loads(r["detail"])["reason"] for r in rows(f, DROPPED))  # why they were dropped
    assert not any("N-OLD" in t for _, t in f.script.calls)  # the old note never rides, however late it was kept
    assert lost_now(f) == set()


def test_a_held_fix_notice_is_not_replayed_after_a_newer_send_back(flow, monkeypatch):
    """Round 2, finding 2: pause, fix round, send back, resume. The held fix notice replays first, but by then a
    newer send-back is on record. A notice checks for newer events when it starts: the outdated fix note is skipped
    silently and only the newer note goes out."""
    f = flow
    working(f)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    s = f.c.app.state.flow
    with s.conn() as c:
        p = s.project(c, PID)
        discovery.write_challenge(c, s.bus, p, "analyst", "The architecture serves the goal.", "ok", actor_id="A-01")
        discovery.write_challenge(c, s.bus, p, "architect", "The brief is testable.", "ok", actor_id="A-02")
        discovery.set_state(c, p, s.bus, stage="verdict")
    f.ok(f.post("/build/dispatcher/pause", {"reason": "x"}))
    f.c.portal.call(s.verdict_write, PID, "A-LEAD", False, "N-FIX", ["Scope"])
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID) or None,
            "the fix notice is held for the resume", 8)
    f.ok(f.post("/discovery/send-back", {"note": "N-NEW"}), 201)
    f.until(lambda: len(f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID)) == 2 or None,
            "the send-back notice is held too", 8)
    assert lost_rows(f) == []  # a pause holds the notices; no kept row is written for them
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: seen(f, "N-NEW") == ["analyst", "architect"], "the newer note reaches both roles", 8)
    f.until(lambda: not f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID),
            "both held notices were replayed", 8)
    assert seen(f, "N-FIX") == []  # the outdated fix note is not replayed alongside the newer one
    assert lost_now(f) == set()


@pytest.mark.parametrize("kind", ["human", "lead"])
def test_a_held_rejection_is_not_replayed_after_a_newer_send_back(flow, monkeypatch, kind):
    """Round 2, finding 2, the rejection side: pause, a rejection is held, a newer send-back is held, resume. The
    held rejection replays first, but the send-back is already on record: the rejection notice skips silently and
    only the newer note goes out. Both rejection branches carry their notice's own creation."""
    f = flow
    working(f)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    s = f.c.app.state.flow
    f.ok(f.post("/build/dispatcher/pause", {"reason": "x"}))
    with s.conn() as c:
        s.discovery_rejected(c, {"id": "AP-1", "project_id": PID, "decider_kind": kind,
                                 "decided_by": "A-01", "decision_note": "N-REJ"})
        c.commit()
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID) or None,
            "the rejection notice is held for the resume", 8)
    f.ok(f.post("/discovery/send-back", {"note": "N-NEW"}), 201)
    f.until(lambda: len(f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID)) == 2 or None,
            "the send-back notice is held too", 8)
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: seen(f, "N-NEW") == ["analyst", "architect"], "the newer note reaches both roles", 8)
    f.until(lambda: not f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID),
            "both held notices were replayed", 8)
    assert seen(f, "N-REJ") == []  # the outdated rejection note is not replayed alongside the newer one
    assert lost_now(f) == set()


def test_a_run_that_ends_without_starting_keeps_the_note_again(flow, monkeypatch):
    """Round 2, finding 3: the claim happens before the adapter starts. A run that ends without the adapter ever
    returning a handle never sent the note: it is kept again in its original place and the role's mark comes back.
    The note rides the next start that really launches."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run  # before the refuse fake: the start that delivers is real
    keep_a_note(f, monkeypatch, "Cut the scope")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    adapter_start = mgr.adapter.start

    async def no_start(spec):
        raise OSError("cli missing")

    monkeypatch.setattr(mgr.adapter, "start", no_start)
    f.ok(f.post("/discovery/messages", {"text": "Hi"}), 202)
    f.until(lambda: len(f.sql("SELECT 1 FROM run WHERE project_id = ? AND exit_reason = 'crashed'", PID)) == 2
            or None, "both runs ended without starting", 8)
    assert lost_now(f) == {"analyst", "architect"}  # the marks came back: the note never went out
    for role in ("analyst", "architect"):
        first = f.sql("SELECT id, detail FROM audit_event WHERE action = ? AND object_id = ? ORDER BY rowid LIMIT 1",
                      LOST, role)[0]
        rd = json.loads(f.sql("SELECT detail FROM audit_event WHERE action = ? AND object_id = ? ORDER BY rowid"
                              " DESC LIMIT 1", LOST, role)[0]["detail"])
        assert rd["text"] == json.loads(first["detail"])["text"]  # the same notice again, word for word
        assert "Cut the scope" in rd["text"] and rd["person"] is True  # the person's note
        assert "without starting" in rd["reason"] and "crashed" in rd["reason"]  # why it was kept again
        assert rd["kept"] == first["id"]  # in its original place: the retry does not reset the clock
    monkeypatch.setattr(mgr.adapter, "start", adapter_start)
    f.ok(f.post("/discovery/messages", {"text": "And again"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the note rides the next starts", 8)
    assert lost_now(f) == set()
    assert len(rows(f, DELIVERED)) == 4  # the two claims of the runs that never started, and the two that delivered


def test_a_run_that_started_and_crashed_does_not_keep_the_note_again(flow, monkeypatch):
    """Round 2, finding 3, the other side of the gate: the adapter started — the note rode the prompt and went out —
    and the run then crashed mid-stream. The end path keeps back only a note that never went out: keeping this one
    again would send the person's note twice."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run  # before the refuse fake: the start that delivers is real
    keep_a_note(f, monkeypatch, "Cut the scope")
    monkeypatch.setattr(mgr, "start_phase_run", real)

    async def broken(client, text, tools):
        raise OSError("agent broke")

    f.script.on["analyst"] = broken
    f.script.on["architect"] = broken
    f.ok(f.post("/discovery/messages", {"text": "Hi"}), 202)
    f.until(lambda: len(f.sql("SELECT 1 FROM run WHERE project_id = ? AND exit_reason = 'crashed'", PID)) == 2
            or None, "both runs crashed after they started", 8)
    assert seen(f, "Cut the scope") == ["analyst", "architect"]  # the note rode both prompts: it went out
    assert lost_now(f) == set()  # started: the end path keeps nothing back again