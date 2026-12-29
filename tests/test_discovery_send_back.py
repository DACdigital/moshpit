"""A send-back note a role cannot take is not silent: the other role still gets it, one audit row names the role
that did not, and the Your move card and the Discovery stage line say so.

A note a role could not take is kept: it goes out when that role next starts, once, and a newer event (a newer
send-back, a fix round, a sign) makes the older kept note stale so it is dropped, not sent alongside.

Real app, fake SDK client. The one fake is the run manager's start, at the boundary where a refused start happens.
"""

import asyncio
import json
import threading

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
    """`start_phase_run` refuses the first start (`all_starts`: every start) and lets the rest through.
    Returns [(role, prompt)] of the starts moshpit was allowed to make, in order."""
    mgr, calls, sent = f.c.app.state.runs, [], []
    roles = {r["id"]: r["role_id"] for r in f.sql("SELECT id, role_id FROM agent WHERE project_id = ?", PID)}

    async def start_run(pid, agent_id, prompt, **kw):
        calls.append(agent_id)
        if all_starts or len(calls) == 1:  # the first start is refused, whatever comes after it
            raise RunError(409, "START_STOPPED", "stopped by you")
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
    f.until(lambda: len(sent) == 1 or None, "the note to the second role")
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
    f.until(lambda: lost_rows(f) or None, "the row for the refused role")
    detail = json.loads(f.sql("SELECT detail FROM audit_event WHERE action = ? ORDER BY rowid", LOST)[0]["detail"])
    assert "stopped by you" in detail["reason"] and "tries" not in detail  # refused at once: why, not how often


def test_the_card_names_the_role_that_did_not_get_the_note(flow, monkeypatch):
    f = flow
    working(f)
    refuse_starts(f, monkeypatch)
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) or None, "the row for the refused role")
    action = card(f)
    assert action["title"] == "Stuck: the analyst did not get the note. Waiting for you: Send back or Sign"
    assert action["screen"] == "discovery" and action["kind"] == "idle"
    assert f.get("/discovery").json()["next"]["text"] == action["title"]  # the stage line says the same


def test_a_note_nobody_can_take_is_one_row_per_role(flow, monkeypatch):
    f = flow
    working(f)
    refuse_starts(f, monkeypatch, all_starts=True)
    f.ok(f.post("/discovery/send-back", {"note": "Again"}), 201)
    f.until(lambda: len(lost_rows(f)) == 2 or None, "a row for every role")
    assert lost_rows(f) == ["analyst", "architect"]  # one per failure, and the second role is still tried
    assert card(f)["title"] == ("Stuck: the analyst and architect did not get the note. "
                                "Waiting for you: Send back or Sign")


# --- the kept note -----------------------------------------------------------------------------------------------


def rows(f, action):
    return f.sql("SELECT object_id, detail FROM audit_event WHERE action = ? ORDER BY rowid", action)


def allow_starts(f, monkeypatch):
    """`start_phase_run` lets every start through. Returns [(role, prompt)] of the starts, in order."""
    mgr, sent = f.c.app.state.runs, []
    roles = {r["id"]: r["role_id"] for r in f.sql("SELECT id, role_id FROM agent WHERE project_id = ?", PID)}

    async def start_run(pid, agent_id, prompt, **kw):
        sent.append((roles[agent_id], prompt))
        return {"id": f"r-{len(sent)}"}

    monkeypatch.setattr(mgr, "start_phase_run", start_run)
    return sent


def record_sends(f, monkeypatch):
    """`send_message` records what goes out at the run. Returns [(run_id, text)]."""
    sent = []

    async def send(pid, run_id, text, ref=None, *, person=False):
        sent.append((run_id, text))

    monkeypatch.setattr(f.c.app.state.runs, "send_message", send)
    return sent


def lost_now(f):
    s = f.c.app.state.flow
    with s.conn() as c:
        return discovery.lost_notes(c, PID)


def keep_a_note(f, monkeypatch, note="Cut the scope"):
    """Discovery is working and every start is refused: the send-back note cannot go out, so it is kept per role."""
    working(f)
    refuse_starts(f, monkeypatch, all_starts=True)
    f.ok(f.post("/discovery/send-back", {"note": note}), 201)
    f.until(lambda: len(lost_rows(f)) == 2 or None, "a row for every role")
    assert lost_rows(f) == ["analyst", "architect"]


async def draws(client, text, tools):
    await tools.design_write("home", MOCKUP, "Home")


async def quiet(client, text, tools):
    pass


def test_a_kept_note_goes_out_once_when_the_role_starts(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch)
    sent = allow_starts(f, monkeypatch)
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: len(sends) == 2 or None, "the note to both roles")
    assert all("Cut the scope" in text for _, text in sends)  # the kept note went out, with its text
    assert sorted(r["object_id"] for r in rows(f, DELIVERED)) == ["analyst", "architect"]
    assert not rows(f, DROPPED)
    assert lost_now(f) == set()  # the not-delivered mark goes away once the note is delivered
    f.ok(f.post("/discovery/messages", {"text": "And again"}), 202)
    f.until(lambda: len(sent) == 4 or None, "both roles started again")
    assert len(sends) == 2  # once: the second start found the note delivered and sent nothing


def test_a_restart_keeps_the_note_and_it_goes_out_once(tmp_path, repo, monkeypatch):
    client1, f1 = make_api(tmp_path, repo, monkeypatch)
    with client1:
        f1.ok(client1.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        keep_a_note(f1, monkeypatch)
    client2, f2 = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client2:
        sent = allow_starts(f2, monkeypatch)
        sends = record_sends(f2, monkeypatch)
        f2.ok(f2.post("/discovery/messages", {"text": "Hello again"}), 202)
        f2.until(lambda: len(sends) == 2 or None, "the note to both roles")
        assert all("Cut the scope" in text for _, text in sends)  # the note survived the restart, with its text
        assert sorted(r["object_id"] for r in rows(f2, DELIVERED)) == ["analyst", "architect"]
        assert lost_now(f2) == set()
        f2.ok(f2.post("/discovery/messages", {"text": "And again"}), 202)
        f2.until(lambda: len(sent) == 4 or None, "both roles started again")
        assert len(sends) == 2  # once, and not again


def test_a_note_refused_for_one_role_is_kept_for_that_role_only(flow, monkeypatch):
    f = flow
    working(f)
    sent = refuse_starts(f, monkeypatch)  # the first start (the analyst) is refused, the rest go through
    f.ok(f.post("/discovery/send-back", {"note": "Cut the scope"}), 201)
    f.until(lambda: lost_rows(f) == ["analyst"] or None, "the row for the refused role")
    role, prompt = sent[0]
    assert role == "architect" and "Cut the scope" in prompt  # the other role got it once, in its prompt
    again = allow_starts(f, monkeypatch)
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "Hello again", "to": "analyst"}), 202)
    f.until(lambda: len(sends) == 1 or None, "the kept note")
    assert "Cut the scope" in sends[0][1]
    f.ok(f.post("/discovery/messages", {"text": "And again", "to": "analyst"}), 202)
    f.until(lambda: len(again) == 2 or None, "the second start")
    assert len(sends) == 1  # once, and not again


def test_two_starts_at_once_deliver_the_note_once(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch)
    allow_starts(f, monkeypatch)
    gate, sending, sends = threading.Event(), threading.Event(), []

    async def slow_send(pid, run_id, text, ref=None, *, person=False):
        sends.append((run_id, text))
        sending.set()
        await asyncio.get_running_loop().run_in_executor(None, gate.wait)  # the loop stays free for the second start

    monkeypatch.setattr(f.c.app.state.runs, "send_message", slow_send)
    s = f.c.app.state.flow
    first = threading.Thread(target=lambda: f.c.portal.call(s.discovery_message, PID, "Hello again", "analyst"))
    first.start()
    assert sending.wait(10), "the first start is mid-send"
    f.c.portal.call(s.discovery_message, PID, "Hello again", "analyst")  # a second start while the first sends
    gate.set()
    first.join(10)
    assert not first.is_alive()
    assert len(sends) == 1  # the note went out once: the second start found it delivered, not kept
    assert len(rows(f, DELIVERED)) == 1


def test_a_refused_send_keeps_the_note_for_a_later_start(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch)
    allow_starts(f, monkeypatch)

    async def refuse_send(pid, run_id, text, ref=None, *, person=False):
        raise RunError(409, "RUN_NOT_ACTIVE", "the run is gone")

    monkeypatch.setattr(f.c.app.state.runs, "send_message", refuse_send)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: len(lost_rows(f)) == 4 or None, "the note kept again")
    kept = [json.loads(r["detail"]) for r in rows(f, LOST)[2:]]
    assert all("Cut the scope" in k["text"] and "run is gone" in k["reason"] for k in kept)
    assert lost_now(f) == {"analyst", "architect"}  # still kept: the roles are still owed the note
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: len(sends) == 2 or None, "the note delivered")
    assert all("Cut the scope" in text for _, text in sends)  # and it goes out when the send works


def test_a_newer_send_back_drops_the_older_kept_note(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch, "First cut")
    sent = allow_starts(f, monkeypatch)
    f.ok(f.post("/discovery/send-back", {"note": "Second cut"}), 201)
    f.until(lambda: len(rows(f, DROPPED)) == 2 or None, "the older note dropped for both roles")
    dropped = rows(f, DROPPED)
    assert sorted(r["object_id"] for r in dropped) == ["analyst", "architect"]
    assert all("sent back" in json.loads(r["detail"])["reason"] for r in dropped)
    assert any("Second cut" in prompt for _, prompt in sent)  # the newer note rode the start, the older is not sent
    assert len(lost_rows(f)) == 2  # the newer note went out in a prompt: no new kept row
    assert lost_now(f) == set()


def test_a_newer_fix_round_drops_the_older_kept_note(flow, monkeypatch):
    f = flow
    keep_a_note(f, monkeypatch, "First cut")
    sent = allow_starts(f, monkeypatch)
    sends = record_sends(f, monkeypatch)
    # challenges are written and the stage set to verdict without runs: the verdict opens the fix round
    s = f.c.app.state.flow
    with s.conn() as c:
        p = s.project(c, PID)
        discovery.write_challenge(c, s.bus, p, "analyst", "The architecture serves the goal.", "ok", actor_id="A-01")
        discovery.write_challenge(c, s.bus, p, "architect", "The brief is testable.", "ok", actor_id="A-02")
        discovery.set_state(c, p, s.bus, stage="verdict")
    f.c.portal.call(s.verdict_write, PID, "A-LEAD", False, "Not yet", ["Scope"])
    f.until(lambda: len(rows(f, DROPPED)) == 2 or None, "the older note dropped for both roles")
    dropped = rows(f, DROPPED)
    assert sorted(r["object_id"] for r in dropped) == ["analyst", "architect"]
    assert all("fix round" in json.loads(r["detail"])["reason"] for r in dropped)
    assert any("Fix round 1" in prompt for _, prompt in sent)  # the newer note rode the start
    assert sends == []  # nothing went out as a message: the older note is stale, the newer rides the prompt
    assert len(rows(f, "opened fix round")) == 1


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
    f.until(lambda: rows(f, DROPPED) or None, "the older note dropped")
    dropped = rows(f, DROPPED)
    assert sorted(r["object_id"] for r in dropped) == ["analyst", "architect"]
    assert all("signed" in json.loads(r["detail"])["reason"] for r in dropped)


def test_a_kept_row_without_text_is_dropped(flow, monkeypatch):
    f = flow
    working(f)
    # a row written before the note text was kept: there is nothing to deliver from it
    s = f.c.app.state.flow
    with s.conn() as c:
        audit.record(c, PID, LOST, "discovery", "analyst", {"tries": 3, "reason": "stopped by you"},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    allow_starts(f, monkeypatch)
    sends = record_sends(f, monkeypatch)
    f.ok(f.post("/discovery/messages", {"text": "Hello again"}), 202)
    f.until(lambda: rows(f, DROPPED) or None, "the drop")
    detail = json.loads(rows(f, DROPPED)[0]["detail"])
    assert "not kept" in detail["reason"]
    assert sends == []  # nothing went out: there was no text to send