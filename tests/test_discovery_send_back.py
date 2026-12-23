"""A send-back note a role cannot take is not silent: the other role still gets it, one audit row names the role
that did not, and the Your move card and the Discovery stage line say so.

Real app, fake SDK client. The one fake is the run manager's start, at the boundary where a refused start happens.
"""

import json

import pytest

from moshpit.flow import discovery
from moshpit.runs.manager import RunError
from tests.flow_env import make_api

PID = "demo"
LOST = "fix note not delivered"  # the one action discovery.lost_notes reads: the stage line names the role from it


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