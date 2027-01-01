"""The notice about a new source is not dropped when the running role refuses it: the role that cannot take it gets
a kept row carrying the text, and the notice rides that role's next start exactly once — the same way a send-back
note is kept. A newer source wins over an older kept notice, however late the older one fails; a restart keeps the
notice; a refusal that comes at once is kept with its reason. A source notice does not supersede a person's kept
note: the person's note rides the role's next start first.

The kept-note mechanism itself is tested in test_discovery_send_back.py and test_kept_note_order.py; the helpers
this file needs are copied here so it runs alone.

Real app, fake SDK client. The pause is a refused send at the manager boundary, as a rate-limit pause leaves it
(test_fix_rounds.py); delivery and the claim at the next start are the real run manager.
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


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def lost_rows(f):
    return [r["object_id"] for r in f.sql("SELECT object_id FROM audit_event WHERE action = ? ORDER BY rowid", LOST)]


def rows(f, action):
    return f.sql("SELECT object_id, detail FROM audit_event WHERE action = ? ORDER BY rowid", action)


def lost_now(f):
    s = f.c.app.state.flow
    with s.conn() as c:
        return discovery.lost_notes(c, PID)


def seen(f, word):
    """Roles whose start prompt or delivered message carries `word`: every adapter invocation, so a notice that went
    out twice shows up twice."""
    return sorted(r for r, t in f.script.calls if word in t)


def live(f, *roles):
    """Start `roles` (default both) and wait until each is live: a live run takes sends, so a refused send is a
    refusal of a running role — the case the notice must survive. Returns {role: run_id}."""
    roles = roles or ("analyst", "architect")
    f.script.on.update({r: None for r in roles})
    for role in roles:
        f.ok(f.post("/discovery/messages", {"text": "Start.", "to": role}), 202)
    return {r: f.until(lambda r=r: f.get("/discovery").json()["runs"][r], f"{r} live", 8) for r in roles}


def gone(f, role):
    """Wait until the role's run is gone from the live view: the next message to the role starts a fresh run, and
    the fresh run claims the kept notice."""
    f.until(lambda: not f.get("/discovery").json()["runs"][role], f"the {role} run is gone", 8)


def pause(f, monkeypatch):
    """The seat refuses sends, as a rate-limit pause leaves it (test_fix_rounds.py): every send to a live run is
    refused with SEAT_PAUSED, and `_deliver` retries and gives up. Returns the real send_message to restore."""
    mgr = f.c.app.state.runs
    send = mgr.send_message

    async def refused(pid, run_id, text, **kw):
        raise RunError(409, "SEAT_PAUSED", "the seat is paused by a rate limit")

    monkeypatch.setattr(mgr, "send_message", refused)
    s = f.c.app.state.flow
    s.max_tries, s.poll_s = 3, 0.01
    return send


def test_pause_add_source_resume_carries_the_notice_once(flow, monkeypatch):
    """The seat refuses while a source arrives: the notice is kept, not dropped — and the role's next start carries
    it exactly once. The role that was not live gets no row: its fresh run reads the sources in its prompt."""
    f = flow
    runs = live(f, "analyst")  # only the analyst runs
    mgr = f.c.app.state.runs
    send = pause(f, monkeypatch)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.until(lambda: lost_rows(f) == ["analyst"], "the refused notice is kept for the analyst", 8)
    assert lost_now(f) == {"analyst"}  # the stage line and the card say the analyst did not get the note
    detail = json.loads(rows(f, LOST)[0]["detail"])
    assert "New source [S-001]" in detail["text"] and detail["kind"] == "new source" and detail["source"] == "S-001"
    assert detail["tries"] == 3  # the seat was paused: how often it tried
    monkeypatch.setattr(mgr, "send_message", send)  # the seat is free again
    f.c.portal.call(mgr.stop, PID, runs["analyst"])
    gone(f, "analyst")
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "New source [S-001]") == ["analyst"], "the notice rides the next start", 8)
    assert [r["object_id"] for r in rows(f, DELIVERED)] == ["analyst"]
    assert lost_now(f) == set()  # the mark goes away once the notice is delivered
    # once: a second start finds the notice delivered, it does not ride again
    run2 = f.until(lambda: f.get("/discovery").json()["runs"]["analyst"], "the analyst is live again", 8)
    f.c.portal.call(mgr.stop, PID, run2)
    gone(f, "analyst")
    f.ok(f.post("/discovery/messages", {"text": "And again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "And again") == ["analyst"], "the analyst started again", 8)
    assert seen(f, "New source [S-001]") == ["analyst"]  # once, and not again


def test_the_notice_refused_for_both_roles_is_kept_once_per_role(flow, monkeypatch):
    """Refused twice, once per role: with both roles live, each refused role gets its own kept row, and each role's
    next start carries it once."""
    f = flow
    runs = live(f)
    mgr = f.c.app.state.runs
    send = pause(f, monkeypatch)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.until(lambda: lost_rows(f) == ["analyst", "architect"], "a row for every role", 8)
    assert lost_now(f) == {"analyst", "architect"}
    monkeypatch.setattr(mgr, "send_message", send)
    for role in ("analyst", "architect"):
        f.c.portal.call(mgr.stop, PID, runs[role])
        gone(f, role)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: seen(f, "New source [S-001]") == ["analyst", "architect"], "the notice rides both starts", 8)
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert lost_now(f) == set()


def test_a_newer_source_beats_an_older_kept_notice(flow, monkeypatch):
    """A newer source arrives while the older notice is kept: the newer wins. The older never goes out — its row
    sits behind the delivered one, unclaimed (a source notice is not staled by a send-back)."""
    f = flow
    runs = live(f, "analyst")
    mgr = f.c.app.state.runs
    send = pause(f, monkeypatch)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.until(lambda: len(lost_rows(f)) == 1, "the first notice is kept", 8)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "More notes."}), 201)
    f.until(lambda: len(lost_rows(f)) == 2, "the second notice is kept too", 8)
    kept = [json.loads(r["detail"]) for r in rows(f, LOST)]
    assert kept[0]["source"] == "S-001" and kept[1]["source"] == "S-002"
    assert kept[1]["made"] > kept[0]["made"]  # the newer notice was made later
    monkeypatch.setattr(mgr, "send_message", send)
    f.c.portal.call(mgr.stop, PID, runs["analyst"])
    gone(f, "analyst")
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "New source [S-002]") == ["analyst"], "the newer notice rides the start", 8)
    assert seen(f, "New source [S-001]") == []  # the older never goes out
    assert [r["object_id"] for r in rows(f, DELIVERED)] == ["analyst"]
    assert lost_now(f) == set()


def test_an_old_notice_that_fails_late_does_not_bury_a_newer_source(flow, monkeypatch):
    """The older notice is still retrying when the newer source arrives: the newer is kept first, the older fails
    late and its row is written last. The claim picks by when the notice was made, not by row order: the newer
    source's notice rides, the older never goes out. (The gate stands in for the retries a paused seat runs.)"""
    f = flow
    runs = live(f, "analyst")
    mgr = f.c.app.state.runs
    send = mgr.send_message
    gate = threading.Event()  # the test thread sets it; the older notice waits on a worker thread

    async def gated(pid, run_id, text, **kw):
        if "S-001" in text:
            await asyncio.to_thread(gate.wait)  # the older notice is still in flight while the newer one arrives
        raise RunError(409, "SEAT_PAUSED", "the seat is paused by a rate limit")

    monkeypatch.setattr(mgr, "send_message", gated)
    s = f.c.app.state.flow
    s.max_tries, s.poll_s = 3, 0.01
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "More notes."}), 201)
    try:
        f.until(lambda: len(lost_rows(f)) == 1, "the newer notice was kept", 8)
        kept = [json.loads(r["detail"]) for r in rows(f, LOST)]
        assert kept[0]["source"] == "S-002"  # the newer row is written first
    finally:
        gate.set()  # never leave a worker thread blocked at teardown, even when a check fails
    f.until(lambda: len(lost_rows(f)) == 2, "the older notice failed late and was kept last", 8)
    kept = [json.loads(r["detail"]) for r in rows(f, LOST)]
    assert kept[1]["source"] == "S-001" and kept[1]["made"] < kept[0]["made"]  # written last, made earlier
    monkeypatch.setattr(mgr, "send_message", send)
    f.c.portal.call(mgr.stop, PID, runs["analyst"])
    gone(f, "analyst")
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "New source [S-002]") == ["analyst"], "the newer notice rides the start", 8)
    assert seen(f, "New source [S-001]") == []  # the older one never goes out
    assert lost_now(f) == set()


def test_a_restart_keeps_the_source_notice_and_it_goes_out_once(tmp_path, repo, monkeypatch):
    client1, f1 = make_api(tmp_path, repo, monkeypatch)
    with client1:
        f1.ok(client1.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        live(f1, "analyst")  # the run dies with the app: the notice is kept for the restart
        pause(f1, monkeypatch)
        f1.ok(f1.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
        f1.until(lambda: lost_rows(f1) == ["analyst"], "the refused notice is kept", 8)
    client2, f2 = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client2:
        assert lost_now(f2) == {"analyst"}  # the notice survived the restart, still owed
        f2.ok(f2.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
        f2.until(lambda: seen(f2, "New source [S-001]") == ["analyst"],
                 "the notice rides the start after the restart", 8)
        assert [r["object_id"] for r in rows(f2, DELIVERED)] == ["analyst"]
        assert lost_now(f2) == set()
        f2.ok(f2.post("/discovery/messages", {"text": "And again", "to": "analyst"}), 202)
        f2.until(lambda: seen(f2, "And again") == ["analyst"], "the analyst was woken again", 8)
        assert seen(f2, "New source [S-001]") == ["analyst"]  # once, and not again


def test_a_notice_refused_at_once_is_kept_with_its_reason(flow, monkeypatch):
    """A refusal that is not retried (the send is refused outright, not paused) is kept with its reason, not with a
    tries count: why the role did not get the notice, as the send-back row says."""
    f = flow
    live(f, "analyst")
    mgr = f.c.app.state.runs

    async def refused(pid, run_id, text, **kw):
        raise RunError(409, "TASK_BUSY", "the seat is busy")

    monkeypatch.setattr(mgr, "send_message", refused)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.until(lambda: lost_rows(f) == ["analyst"], "the notice is kept", 8)
    detail = json.loads(rows(f, LOST)[0]["detail"])
    assert "seat is busy" in detail["reason"] and "tries" not in detail  # refused at once: why, not how often
    assert detail["kind"] == "new source" and "New source [S-001]" in detail["text"]


def test_a_kept_source_notice_does_not_supersede_an_older_send_back_note(flow, monkeypatch):
    """Review round 1: the seat refuses while the human sends back — that note is kept — and a source arrives, whose
    notice is kept too. The role's next start must carry the person's note: a source notice is a reminder, the source's
    information rides every fresh run's prompt; the send-back note rides nowhere else. It must not be swallowed by the
    newer notice, and its "did not get the note" mark must not go away with it."""
    f = flow
    runs = live(f)  # both roles live
    mgr = f.c.app.state.runs
    send = pause(f, monkeypatch)  # the seat refuses: the send-back and the source notice are both kept
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) == ["analyst", "architect"], "the send-back note is kept for both roles", 8)
    f.ok(f.post("/discovery/sources", {"kind": "text", "text": "Plain notes."}), 201)
    f.until(lambda: len(lost_rows(f)) == 4, "the source notice is kept for both roles too", 8)
    monkeypatch.setattr(mgr, "send_message", send)  # the seat is free again
    f.c.portal.call(mgr.stop, PID, runs["analyst"])
    gone(f, "analyst")
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst"], "the person's note rides the start", 8)
    assert seen(f, "New source [S-001]") == []  # the notice does not ride: the fresh prompt carries the source
    kept = f.sql("SELECT id FROM audit_event WHERE action = ? AND object_id = 'analyst'"
                 " AND json_extract(detail, '$.text') LIKE ?", LOST, "%Cut the scope%")
    assert len(kept) == 1  # the analyst's send-back note, one row
    delivered = rows(f, DELIVERED)
    assert [r["object_id"] for r in delivered] == ["analyst"]
    assert json.loads(delivered[0]["detail"])["kept"] == kept[0]["id"]  # the claim named the person's note
    assert lost_now(f) == {"architect"}  # the analyst's marks resolved; the architect still owes both notes
