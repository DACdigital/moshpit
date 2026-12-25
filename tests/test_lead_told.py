"""A lead that does not take a message: the verdict is asked again, and a notice that was not delivered is written down."""

import asyncio
import json

import pytest

from moshpit import audit, stops
from moshpit.flow import discovery
from moshpit.gates.approvals import GateError
from moshpit.runs.manager import RunError
from moshpit.workers.base import AuthStatus
from tests.flow_env import make_api
from tests.test_discovery_next import DONE, PID, flow, make_lead_busy, nxt, project_state  # noqa: F401  (flow is a fixture)

PROPOSAL = ("cut", "Cut the list", "too big", "smaller", "lower", "low", "drop the list", "high")


def audits(f, action):
    return [(r["object_type"], json.loads(r["detail"])) for r in
            f.sql("SELECT object_type, detail FROM audit_event WHERE action = ? ORDER BY rowid", action)]


def lead_that_answers_after(f, monkeypatch, refusals, then=lambda: None):
    """A lead that refuses `refusals` sends and takes the next one. `then` runs on the last refusal."""
    s = f.c.app.state.flow
    make_lead_busy(s, monkeypatch)
    sends = []

    async def send(pid, run_id, text):
        sends.append(text)
        if len(sends) == refusals:
            then()
        if len(sends) <= refusals:
            raise RunError(409, "TURN_RUNNING", "busy")

    monkeypatch.setattr(s.get_mgr(), "send_message", send)
    return sends


def ask_verdict(f):
    project_state(f, stage="verdict", **DONE)
    asyncio.run(f.c.app.state.flow._start_verdict(PID))


def test_the_verdict_is_asked_again_and_the_lead_takes_it(flow, monkeypatch):
    sends = lead_that_answers_after(flow, monkeypatch, 4)  # the first ask (3 sends) gives up
    ask_verdict(flow)
    assert len(sends) == 5 and project_state(flow)["lead_silent"] is False
    assert audits(flow, "lead did not answer") == []


def test_three_asks_then_it_waits_for_the_person_and_says_so(flow, monkeypatch):
    sends = lead_that_answers_after(flow, monkeypatch, 100)
    ask_verdict(flow)
    assert len(sends) == 9
    assert nxt(flow)["text"] == "Lead did not answer. Waiting for you: Send back or Sign"
    assert audits(flow, "lead did not answer") == [("discovery", {"tries": 3, "asks": 3})]


@pytest.mark.parametrize("moved", ["sent back", "a new fix round", "verdict written"])
@pytest.mark.parametrize("when", [3, 9])
def test_a_round_that_is_over_is_not_asked_again(flow, monkeypatch, moved, when):
    s = flow.c.app.state.flow

    def move():
        with s.conn() as c:
            if moved == "a new fix round":
                audit.record(c, PID, "opened fix round", "discovery", "fix", {}, actor_type="moshpit", actor_id="moshpit")
                c.commit()
            else:
                stage = "working" if moved == "sent back" else "ready"
                discovery.set_state(c, s.project(c, PID), s.bus, stage=stage)

    sends = lead_that_answers_after(flow, monkeypatch, 100, lambda: None)
    real = s.get_mgr().send_message

    async def send(pid, run_id, text):
        if len(sends) == when - 1:
            move()
        await real(pid, run_id, text)

    monkeypatch.setattr(s.get_mgr(), "send_message", send)
    ask_verdict(flow)
    assert len(sends) == when and project_state(flow)["lead_silent"] is False
    assert audits(flow, "lead did not answer") == []


def test_a_stopped_lead_is_asked_once(flow, monkeypatch):
    asks = []

    async def held(pid, text):
        asks.append(text)
        raise GateError(409, stops.STOPPED, "stopped")

    monkeypatch.setattr(flow.c.app.state.flow, "_ask_lead", held)
    ask_verdict(flow)
    assert len(asks) == 1 and project_state(flow)["lead_silent"] is True


@pytest.mark.parametrize("refusals, rows", [(100, [("task", {"code": "X"})]), (0, [])])
def test_a_stuck_task_the_lead_was_not_told_of_is_written_down(flow, monkeypatch, refusals, rows):
    lead_that_answers_after(flow, monkeypatch, refusals)
    asyncio.run(flow.c.app.state.flow._tell_lead_stuck(PID, "T-1", "it stopped", "Why.", "X"))
    assert audits(flow, "could not tell the lead") == rows


def accept_a_proposal(f):
    a = f.c.app.state.flow.propose(PID, "advisor", None, *PROPOSAL)
    f.ok(f.decide(a["id"]))
    return a["id"]


@pytest.mark.parametrize("refusals", [100, 0])
def test_an_accepted_proposal_the_lead_did_not_get_is_written_down(flow, monkeypatch, refusals):
    sends = lead_that_answers_after(flow, monkeypatch, refusals)
    aid = accept_a_proposal(flow)
    flow.until(lambda: len(sends) == min(refusals + 1, 3) and not flow.c.app.state.flow.background, "sent")
    rows = flow.sql("SELECT object_id FROM audit_event WHERE action = 'could not tell the lead'")
    assert [r["object_id"] for r in rows] == ([aid] if refusals else [])


def test_an_accepted_proposal_a_stop_holds_is_kept_for_later(flow):
    flow.c.post("/v1/stop-all")
    accept_a_proposal(flow)
    held = flow.until(lambda: flow.sql("SELECT step, args FROM held_step"), "kept")
    assert [r["step"] for r in held] == ["_tell_lead_proposal"]
    assert audits(flow, "could not tell the lead") == []


def test_a_stuck_notice_that_raises_is_written_down_too(flow, monkeypatch):
    async def broken(pid, text):
        raise RuntimeError("no lead")

    monkeypatch.setattr(flow.c.app.state.flow, "_ask_lead", broken)
    asyncio.run(flow.c.app.state.flow._tell_lead_stuck(PID, "T-1", "it stopped", "Why.", "X"))
    assert audits(flow, "could not tell the lead") == [("task", {"code": "X"})]


async def login_expired(*args):
    return AuthStatus(False, detail="login expired")


def lead_that_cannot_start(f, monkeypatch, how):
    mgr = f.c.app.state.runs
    if how == "the run fails":  # the adapter is the boundary: the run is written as failed, nothing is raised
        mgr.auth_check = True
        monkeypatch.setattr(mgr.adapter, "check", login_expired)
    else:
        async def refused(*args, **kw):
            raise RunError(422, "UNKNOWN_MCP_SERVER", "no such server")

        monkeypatch.setattr(mgr, "start_lead", refused)


def lead_runs_written(f):
    return f.sql("SELECT r.status FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                 " JOIN project p ON p.id = r.project_id WHERE a.role_id = p.lead_role")


def settle(f):
    f.until(lambda: not f.c.app.state.flow.background, "the background steps ended")


FAILS = ["the run fails", "the start is refused"]


@pytest.mark.parametrize("how", FAILS)
def test_a_proposal_to_a_lead_that_cannot_start_is_written_down(flow, monkeypatch, how):
    lead_that_cannot_start(flow, monkeypatch, how)
    aid = accept_a_proposal(flow)
    rows = flow.until(lambda: flow.sql("SELECT object_id FROM audit_event WHERE action = 'could not tell the lead'"),
                      "written down")
    assert [r["object_id"] for r in rows] == [aid]


@pytest.mark.parametrize("how", FAILS)
def test_a_stuck_notice_to_a_lead_that_cannot_start_is_written_down(flow, monkeypatch, how):
    lead_that_cannot_start(flow, monkeypatch, how)
    flow.c.portal.call(flow.c.app.state.flow._tell_lead_stuck, PID, "T-1", "it stopped", "Why.", "X")
    assert audits(flow, "could not tell the lead") == [("task", {"code": "X"})]


@pytest.mark.parametrize("how", FAILS)
def test_a_verdict_a_lead_cannot_start_for_waits_for_the_person_at_once(flow, monkeypatch, how):
    lead_that_cannot_start(flow, monkeypatch, how)
    project_state(flow, stage="verdict", **DONE)
    s = flow.c.app.state.flow
    with pytest.raises(GateError):
        flow.c.portal.call(s._start_verdict, PID)
    assert nxt(flow)["text"] == "Lead did not answer. Waiting for you: Send back or Sign"
    assert audits(flow, "lead did not answer") == [("discovery", {"tries": s.max_tries, "asks": 1})]
    assert len(lead_runs_written(flow)) == (1 if how == "the run fails" else 0)


def test_no_ask_after_the_discovery_was_signed(flow, monkeypatch):
    s = flow.c.app.state.flow

    def sign():
        with s.conn() as c:
            c.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (PID,))
            c.commit()

    sends = lead_that_answers_after(flow, monkeypatch, 100, sign)
    ask_verdict(flow)
    assert len(sends) == 3 and audits(flow, "lead did not answer") == []


@pytest.mark.parametrize("moved", ["sent back", "signed"])
def test_no_first_ask_when_the_round_ended_during_the_challenges(flow, monkeypatch, moved):
    s, asked = flow.c.app.state.flow, []

    async def ask(pid, text):
        asked.append(text)
        return False

    async def deliver(pid, role, text, *, fresh=True):
        with s.conn() as c:
            if moved == "signed":
                c.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (PID,))
                c.commit()
            else:
                discovery.set_state(c, s.project(c, PID), s.bus, stage="working")

    challenge = {"verdict": "partly", "text": "Check this."}
    monkeypatch.setattr(discovery, "read_challenge", lambda repo: {"architect_on_brief": challenge,
                                                                   "ba_on_architecture": None})
    monkeypatch.setattr(s, "_deliver", deliver)
    monkeypatch.setattr(s, "_ask_lead", ask)
    ask_verdict(flow)
    assert asked == [] and audits(flow, "lead did not answer") == []


@pytest.mark.parametrize("stage, silent", [("verdict", True), ("working", False)])
def test_a_restart_during_the_verdict_tells_the_person_to_act(tmp_path, repo, monkeypatch, stage, silent):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        project_state(f, stage=stage, **DONE)
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client:
        assert project_state(f)["lead_silent"] is silent
        if silent:
            assert nxt(f)["text"] == "Lead did not answer. Waiting for you: Send back or Sign"
