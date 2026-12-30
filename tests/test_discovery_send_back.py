"""A send-back note a role cannot take is not silent: the other role still gets it, one audit row names the role
that did not, and the Your move card and the Discovery stage line say so.

A note a role could not take is kept until its next start really launches: the manager asks the flow for the kept
note at the launch moment and the note rides the start prompt, claimed once. A pause holds the notice and replays
it on resume; a queued run stopped before it launches leaves the note kept; a launch that fails after the claim
keeps the note again in its original place. A newer event (a newer send-back, a fix round, a rejection, a sign)
makes the older kept note stale so it is dropped, not sent alongside. The late-notice ordering, the held notices
and the re-keep rules are tested in test_kept_note_order.py.

Real app, fake SDK client. Kept rows come from a refused start at the boundary; delivery is exercised with the
real run manager.
"""

import json

import pytest

from moshpit import audit
from moshpit.flow import discovery
from moshpit.runs.manager import RunError
from tests.flow_env import ARCH, BRIEF, MOCKUP, make_api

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


def card(f):
    return f.get("/next").json()["action"]


def test_the_first_role_refused_does_not_stop_the_note_to_the_second(flow, monkeypatch):
    f = flow
    working(f)
    sent = refuse_starts(f, monkeypatch)
    f.ok(f.post("/discovery/send-back", {"note": "Phase 1 is too big"}), 201)
    f.until(lambda: len(sent) == 1 or None, "the note to the second role", 8)
    role, prompt = sent[0]
    assert role == "architect"  # the analyst was the one refused
    assert "The human sent Discovery back to fix." in prompt and "Note: Phase 1 is too big" in prompt
    assert prompt.endswith("Who acts next: Analyst and architect working.")
    assert lost_rows(f) == ["analyst"]  # one row, for the role that was refused: the other one got its note


def test_the_row_says_why_the_role_did_not_get_the_note(flow, monkeypatch):
    f = flow
    working(f)
    refuse_starts(f, monkeypatch)
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) or None, "the row for the refused role", 8)
    detail = json.loads(f.sql("SELECT detail FROM audit_event WHERE action = ? ORDER BY rowid", LOST)[0]["detail"])
    assert "stopped by you" in detail["reason"] and "tries" not in detail  # refused at once: why, not how often


def test_the_card_names_the_role_that_did_not_get_the_note(flow, monkeypatch):
    f = flow
    working(f)
    refuse_starts(f, monkeypatch)
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) or None, "the row for the refused role", 8)
    action = card(f)
    assert action["title"] == "Stuck: the analyst did not get the note. Waiting for you: Send back or Sign"
    assert action["screen"] == "discovery" and action["kind"] == "idle"
    assert f.get("/discovery").json()["next"]["text"] == action["title"]  # the stage line says the same


def test_a_note_nobody_can_take_is_one_row_per_role(flow, monkeypatch):
    f = flow
    working(f)
    refuse_starts(f, monkeypatch, all_starts=True)
    f.ok(f.post("/discovery/send-back", {"note": "Again"}), 201)
    f.until(lambda: len(lost_rows(f)) == 2 or None, "a row for every role", 8)
    assert lost_rows(f) == ["analyst", "architect"]  # one per failure, and the second role is still tried
    assert card(f)["title"] == ("Stuck: the analyst and architect did not get the note. "
                                "Waiting for you: Send back or Sign")


# --- the kept note -----------------------------------------------------------------------------------------------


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


async def draws(client, text, tools):
    await tools.design_write("home", MOCKUP, "Home")


async def quiet(client, text, tools):
    pass


def test_pause_send_back_resume_carries_the_note_once(flow, monkeypatch):
    """Condition (a): a pause holds the notice instead of keeping a row for it; the resume replays it, and each
    role gets it exactly once — the replay and a kept row must not both carry it."""
    f = flow
    working(f)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/build/dispatcher/pause", {"reason": "x"}))
    f.ok(f.post("/discovery/send-back", {"note": "NOTE-ONE"}), 201)
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID) or None,
            "the notice is held for the resume", 8)
    assert lost_rows(f) == []  # a pause holds the notice; no kept row is written for it
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: seen(f, "NOTE-ONE") == ["analyst", "architect"], "each role gets it exactly once", 8)
    assert not rows(f, DELIVERED) and not rows(f, DROPPED)  # the replay rides the prompts: nothing to claim, nothing to drop
    assert lost_now(f) == set()


def test_a_fix_round_during_a_pause_replays_on_resume(flow, monkeypatch):
    """The same hold for a fix round opened while dispatch is paused: the notice is held, the resume replays it."""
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
    f.c.portal.call(s.verdict_write, PID, "A-LEAD", False, "Not yet", ["Scope"])
    f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE project_id = ?", PID) or None,
            "the fix notice is held for the resume", 8)
    assert lost_rows(f) == []
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: seen(f, "Fix round 1") == ["analyst", "architect"], "the fix note reaches both on the resume", 8)
    assert not rows(f, DELIVERED) and not rows(f, DROPPED)


def test_a_kept_note_goes_out_once_when_the_role_starts(flow, monkeypatch):
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run  # before the refuse fake: the start that delivers is real
    keep_a_note(f, monkeypatch)
    monkeypatch.setattr(mgr, "start_phase_run", real)  # the real manager: the note rides the start prompt
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the kept note rides both starts", 8)
    assert seen(f, "Hello again") == ["analyst", "architect"]
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert not rows(f, DROPPED)
    assert lost_now(f) == set()  # the not-delivered mark goes away once the note is delivered
    f.ok(f.post("/discovery/messages", {"text": "And again"}), 202)
    f.until(lambda: seen(f, "And again") == ["analyst", "architect"], "both roles started again", 8)
    assert seen(f, "Cut the scope") == ["analyst", "architect"]  # once: the second start found the note delivered


def test_a_queued_start_carries_the_note_when_the_queue_drains(flow, monkeypatch):
    """Finding 2: a start that is queued carries the note when its queued run really launches."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "Cut the scope")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = ?", (PID,))
        c.commit()
    f.ok(f.post("/discovery/messages", {"text": "Hello one"}), 202)
    f.until(lambda: len(mgr.queued(PID)) == 2, "both runs are queued", 8)
    assert seen(f, "Cut the scope") == []  # queued, not launched: the note has not gone out
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 6 WHERE id = ?", (PID,))
        c.commit()
    f.c.portal.call(mgr.wake_queue)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the note rides the queued starts", 8)
    assert seen(f, "Hello one") == ["analyst", "architect"]
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert lost_now(f) == set()


def test_a_queued_run_stopped_before_it_launches_leaves_the_note_kept(flow, monkeypatch):
    """Condition (b): a queued run that is stopped before it launches never claims, so both roles are still owed
    the note — and nothing was written as delivered before a run existed."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "Cut the scope")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = ?", (PID,))
        c.commit()
    f.ok(f.post("/discovery/messages", {"text": "Hello one"}), 202)
    f.until(lambda: len(mgr.queued(PID)) == 2, "both runs are queued", 8)
    assert f.script.calls == []  # nothing launched: the note has not gone out
    for q in mgr.queued(PID):
        f.c.portal.call(mgr.stop, PID, q["run_id"])
    f.until(lambda: mgr.queued(PID) == [], "the queue is empty", 8)
    assert lost_now(f) == {"analyst", "architect"}  # stopped before the launch: both roles are still owed the note
    assert not rows(f, DELIVERED) and not rows(f, DROPPED)
    assert f.script.calls == []
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 6 WHERE id = ?", (PID,))
        c.commit()
    f.ok(f.post("/discovery/messages", {"text": "Hello two"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the note goes out when the runs start", 8)
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert lost_now(f) == set()


def test_a_restart_keeps_the_note_and_it_goes_out_once(tmp_path, repo, monkeypatch):
    client1, f1 = make_api(tmp_path, repo, monkeypatch)
    with client1:
        f1.ok(client1.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        keep_a_note(f1, monkeypatch)
    client2, f2 = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client2:
        assert lost_now(f2) == {"analyst", "architect"}  # the note survived the restart, still owed
        f2.ok(f2.post("/discovery/messages", {"text": "Hello again"}), 202)
        f2.until(lambda: seen(f2, "Cut the scope") == ["analyst", "architect"],
                 "the note rides the starts after the restart", 8)
        assert sorted(r["object_id"] for r in rows(f2, DELIVERED)) == ["analyst", "architect"]
        assert lost_now(f2) == set()
        f2.ok(f2.post("/discovery/messages", {"text": "And again"}), 202)
        f2.until(lambda: seen(f2, "And again") == ["analyst", "architect"], "both roles started again", 8)
        assert seen(f2, "Cut the scope") == ["analyst", "architect"]  # once, and not again


def test_a_restart_with_a_queued_run_keeps_the_note(tmp_path, repo, monkeypatch):
    """Case 9: the queue dies with the app; a run that never launched never claimed, so the note is still owed
    after the restart — and no row said it was delivered before a run existed."""
    client1, f1 = make_api(tmp_path, repo, monkeypatch)
    with client1:
        f1.ok(client1.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        mgr = f1.c.app.state.runs
        real = mgr.start_phase_run
        keep_a_note(f1, monkeypatch, "Cut the scope")
        monkeypatch.setattr(mgr, "start_phase_run", real)
        f1.script.on["analyst"] = quiet
        f1.script.on["architect"] = quiet
        with f1.c.app.state.flow.conn() as c:
            c.execute("UPDATE project SET max_parallel_agents = 0 WHERE id = ?", (PID,))
            c.commit()
        f1.ok(f1.post("/discovery/messages", {"text": "Hello one"}), 202)
        f1.until(lambda: len(mgr.queued(PID)) == 2, "both runs are queued", 8)
        assert f1.script.calls == []  # queued when the app goes down: nothing launched
    client2, f2 = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client2:
        f2.script.on["analyst"] = quiet
        f2.script.on["architect"] = quiet
        with f2.c.app.state.flow.conn() as c:
            c.execute("UPDATE project SET max_parallel_agents = 6 WHERE id = ?", (PID,))
            c.commit()
        assert lost_now(f2) == {"analyst", "architect"}  # the note is still owed after the restart
        assert not rows(f2, DELIVERED) and not rows(f2, DROPPED)
        f2.ok(f2.post("/discovery/messages", {"text": "Hello two"}), 202)
        f2.until(lambda: seen(f2, "Cut the scope") == ["analyst", "architect"], "the note rides the fresh starts", 8)
        assert sorted(r["object_id"] for r in rows(f2, DELIVERED)) == ["analyst", "architect"]
        assert lost_now(f2) == set()


def test_a_note_refused_for_one_role_is_kept_for_that_role_only(flow, monkeypatch):
    f = flow
    working(f)
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run  # before the refuse fake: the start that delivers is real
    sent = refuse_starts(f, monkeypatch)  # the first start (the analyst) is refused, the rest go through
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) == ["analyst"] or None, "the row for the refused role", 8)
    role, prompt = sent[0]
    assert role == "architect" and "Cut the scope" in prompt  # the other role got it once, in its prompt
    monkeypatch.setattr(mgr, "start_phase_run", real)  # the real manager: the analyst's start is real
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst"], "the kept note in the analyst's start", 8)
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst"]
    assert lost_now(f) == set()  # the analyst got it; the architect never had a kept row
    f.ok(f.post("/discovery/messages", {"text": "And again", "to": "analyst"}), 202)
    f.until(lambda: seen(f, "And again") == ["analyst"], "the second start", 8)
    assert seen(f, "Cut the scope") == ["analyst"]  # once, and not again


def test_a_failed_launch_keeps_the_note_in_its_original_place(flow, monkeypatch):
    """Finding 4: a launch that fails after the claim keeps the note again in its original place — the re-kept row
    carries the first row's id, so the chain keeps its origin."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run  # before the refuse fake: the start that delivers is real
    keep_a_note(f, monkeypatch, "Cut the scope")
    s = f.c.app.state.flow
    k1 = f.sql("SELECT id FROM audit_event WHERE action = ? AND object_id = 'analyst' ORDER BY rowid LIMIT 1", LOST)[0]["id"]
    held = f.c.portal.call(s.kept_note_at_launch, PID, "analyst")  # the manager's launch-time claim
    assert held["kept"] == k1  # the claim carries the row it claimed
    f.c.portal.call(s.launch_failed_kept, PID, "analyst", held, "the database is gone")
    f.until(lambda: len(rows(f, LOST)) == 3 or None, "the note kept again", 8)
    rekept = json.loads(rows(f, LOST)[2]["detail"])
    assert rekept["kept"] == k1 and rekept["person"] is True  # the first row's place, the person's note
    assert "the database is gone" in rekept["reason"] and "Cut the scope" in rekept["text"]
    assert lost_now(f) == {"analyst", "architect"}  # still owed: the launch failed after the claim
    # and it goes out when a start really works
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the note rides the prompts", 8)
    assert lost_now(f) == set()


def test_a_rekept_row_keeps_its_origin_when_it_is_claimed(flow):
    """Finding 4, the read side: a re-kept row is claimed with the first row's id, so staleness is judged from when
    the note was first written, not from the retry."""
    f = flow
    working(f)
    s = f.c.app.state.flow
    with s.conn() as c:
        audit.record(c, PID, LOST, "discovery", "analyst", {"tries": 1, "text": "Cut the scope", "kind": "send back"},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    k1 = f.sql("SELECT id FROM audit_event WHERE action = ? AND object_id = 'analyst' ORDER BY rowid LIMIT 1", LOST)[0]["id"]
    held = f.c.portal.call(s.kept_note_at_launch, PID, "analyst")
    assert held["kept"] == k1  # the first claim carries the row it claimed
    f.c.portal.call(s.launch_failed_kept, PID, "analyst", held, "the launch failed")
    held2 = f.c.portal.call(s.kept_note_at_launch, PID, "analyst")
    assert held2["kept"] == k1  # the re-kept row claims its origin, not its own id
    assert held2["text"] == "Cut the scope"


def test_a_lead_rejection_replaces_an_older_kept_note(flow, monkeypatch):
    """Finding 3: the lead's rejection of a document is a newer event than an older kept note: the older note is
    dropped, not sent alongside the newer one."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "OLD-NOTE")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    s = f.c.app.state.flow
    with s.conn() as c:
        s.discovery_rejected(c, {"id": "AP-1", "project_id": PID, "decider_kind": "lead",
                                 "decided_by": "A-lead", "decision_note": "NEW-NOTE"})
        c.commit()
    f.until(lambda: seen(f, "NEW-NOTE") == ["analyst", "architect"], "the newer note rides the prompts", 8)
    f.until(lambda: len(rows(f, DROPPED)) == 2, "the older note dropped for both roles", 8)
    assert all("rejected" in json.loads(r["detail"])["reason"] for r in rows(f, DROPPED))
    assert not any("OLD-NOTE" in t for _, t in f.script.calls)  # the older note is not sent alongside
    assert lost_now(f) == set()


def test_a_newer_send_back_drops_the_older_kept_note(flow, monkeypatch):
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "First cut")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/discovery/send-back", {"note": "Second cut"}), 201)
    f.until(lambda: len(rows(f, DROPPED)) == 2, "the older note dropped for both roles", 8)
    assert sorted(r["object_id"] for r in rows(f, DROPPED)) == ["analyst", "architect"]
    assert all("sent back" in json.loads(r["detail"])["reason"] for r in rows(f, DROPPED))
    f.until(lambda: seen(f, "Second cut") == ["analyst", "architect"], "the newer note rides the prompts", 8)
    assert lost_now(f) == set()


def test_a_newer_fix_round_drops_the_older_kept_note(flow, monkeypatch):
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "First cut")
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    s = f.c.app.state.flow
    with s.conn() as c:
        p = s.project(c, PID)
        discovery.write_challenge(c, s.bus, p, "analyst", "The architecture serves the goal.", "ok", actor_id="A-01")
        discovery.write_challenge(c, s.bus, p, "architect", "The brief is testable.", "ok", actor_id="A-02")
        discovery.set_state(c, p, s.bus, stage="verdict")
    f.c.portal.call(s.verdict_write, PID, "A-LEAD", False, "Not yet", ["Scope"])
    f.until(lambda: len(rows(f, DROPPED)) == 2, "the older note dropped for both roles", 8)
    assert sorted(r["object_id"] for r in rows(f, DROPPED)) == ["analyst", "architect"]
    assert all("fix round" in json.loads(r["detail"])["reason"] for r in rows(f, DROPPED))
    f.until(lambda: seen(f, "Fix round 1") == ["analyst", "architect"], "the fix notice rides the prompts", 8)
    assert lost_now(f) == set()
    assert len(rows(f, "opened fix round")) == 1  # the fix round itself happened once


def test_signing_drops_the_older_kept_note(flow, monkeypatch):
    f = flow
    real_start = f.c.app.state.runs.start_phase_run  # before the refuse fake: the designer run must be real
    keep_a_note(f, monkeypatch, "First cut")
    # the documents are complete without runs, then Discovery is signed and decided
    s = f.c.app.state.flow
    with s.conn() as c:
        p = s.project(c, PID)
        for k, v in BRIEF.items():
            discovery.update_section(c, s.bus, p, k, v, True, actor_type="moshpit", actor_id="moshpit")
        for k, v in ARCH.items():
            discovery.update_section(c, s.bus, p, k, v, True, actor_type="moshpit", actor_id="moshpit")
    monkeypatch.setattr(f.c.app.state.runs, "start_phase_run", real_start)  # runs are real again: the designer writes
    f.script.on["designer"] = draws
    f.script.on["architect"] = quiet
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    f.ok(f.decide(a["id"]))
    assert f.phase()["design"] == "active"
    assert rows(f, "signed documents")  # the sign event is there
    f.ok(f.post("/design/start"), 201)  # the designer saves a version: feasibility asks the architect
    f.until(lambda: rows(f, DROPPED) or None, "the older note dropped", 8)
    dropped = rows(f, DROPPED)
    assert sorted(r["object_id"] for r in dropped) == ["analyst", "architect"]
    assert all("signed" in json.loads(r["detail"])["reason"] for r in dropped)


def test_a_signed_project_drops_the_kept_note_at_the_claim(flow, monkeypatch):
    """Nit 7: a project signed without the bulk drop reaching a role (the bulk drop only touches roles with a kept
    row at that moment) drops the note at the claim: the reason names the signature."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "Cut the scope")
    s = f.c.app.state.flow
    with s.conn() as c:
        audit.record(c, PID, "signed documents", "discovery", PID, {}, actor_type="moshpit", actor_id="moshpit")
        c.commit()
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: len(rows(f, DROPPED)) == 2, "the kept note dropped as stale at the claim", 8)
    assert all("signed" in json.loads(r["detail"])["reason"] for r in rows(f, DROPPED))
    assert not rows(f, DELIVERED)  # dropped, not delivered: nothing rode a prompt
    assert lost_now(f) == set()


def test_a_persons_note_keeps_its_person_flag(flow, monkeypatch):
    """Nit 6: a send-back is the person's own note: the kept rows say so, and the delivery stays the person's."""
    f = flow
    mgr = f.c.app.state.runs
    real = mgr.start_phase_run
    keep_a_note(f, monkeypatch, "Cut the scope")
    kept = [json.loads(r["detail"]) for r in rows(f, LOST)]
    assert len(kept) == 2 and all(k["person"] is True for k in kept)
    monkeypatch.setattr(mgr, "start_phase_run", real)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: seen(f, "Cut the scope") == ["analyst", "architect"], "the note goes out", 8)
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert lost_now(f) == set()


def test_a_kept_row_without_text_keeps_its_mark(flow, monkeypatch):
    """Nit 8, inverted: a row written before the note text was kept has nothing to deliver from, and nobody got the
    note — so the row is not dropped and the mark stays."""
    f = flow
    working(f)
    s = f.c.app.state.flow
    with s.conn() as c:
        audit.record(c, PID, LOST, "discovery", "analyst", {"tries": 3, "reason": "stopped by you"},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    f.script.on["analyst"] = quiet
    f.script.on["architect"] = quiet
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: seen(f, "Hello again") == ["analyst", "architect"], "both roles start", 8)
    assert not rows(f, DROPPED)  # the textless row is not dropped: nobody got the note, the mark stays
    assert not rows(f, DELIVERED)  # and nothing was claimed from it
    assert lost_now(f) == {"analyst"}  # the mark is still there for the analyst