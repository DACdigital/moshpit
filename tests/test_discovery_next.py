"""Who acts next in Discovery: the line on the stage, the table the guards share, and the same line in agent texts.

Real app, fake SDK client. The agent texts are read where moshpit sends them (patched `_deliver` and `_ask_lead`).
"""

import itertools
import re
import threading

import pytest

from moshpit.flow import discovery, discovery_next
from moshpit.flow.discovery_next import ACCEPTS, ACTIONS, next_actor
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.flow_env import ARCH, BRIEF, ESTIMATE, make_api
from tests.waiting import hold_open

PID = "demo"
BOTH = ["analyst", "architect"]


def st(stage, *, ready=(False, False), challenged=(False, False), best=None, silent=False):
    return {"stage": stage, "ba_ready": ready[0], "architect_ready": ready[1], "ba_challenged": challenged[0],
            "architect_challenged": challenged[1], "verdict": None if best is None else {"best": best},
            "lead_silent": silent}


def accepted(res, stage):
    """The named actor has a tool or button that the stage accepts."""
    actors = BOTH if res["actor"] == "both" else [res["actor"]]
    return all(any(discovery_next.accepts(t, stage) for t in ACTIONS[a]) for a in actors)


# transitions, on the pure function and the table the guards use -------------------------------------------

def test_not_started_to_working():
    before = next_actor(st("not_started"), [], False, False)
    assert before == {"actor": "human", "text": "Waiting for you: tell the analyst what you want to build", "can_act": True}
    assert accepted(before, "not_started")
    after = next_actor(st("working"), BOTH, False, False)
    assert after == {"actor": "both", "text": "Analyst and architect working", "can_act": True}
    assert accepted(after, "working")
    one = next_actor(st("working", ready=(True, False)), BOTH, False, False)
    assert (one["actor"], one["text"], one["can_act"]) == ("architect", "Architect working", True)
    assert next_actor(st("working", ready=(False, True)), BOTH, False, False)["text"] == "Analyst working"


def test_working_to_challenge():
    res = next_actor(st("challenge", ready=(True, True)), BOTH, False, False)
    assert res == {"actor": "both", "text": "Analyst and architect challenging", "can_act": True}
    assert accepted(res, "challenge")
    one = next_actor(st("challenge", ready=(True, True), challenged=(True, False)), BOTH, False, False)
    assert (one["actor"], one["text"], one["can_act"]) == ("architect", "Architect challenging", True)


def test_challenge_to_verdict():
    res = next_actor(st("verdict", ready=(True, True), challenged=(True, True)), BOTH, True, False)
    assert res == {"actor": "lead", "text": "Lead judging", "can_act": True}
    assert accepted(res, "verdict")
    assert next_actor(st("verdict"), BOTH, False, False)["text"] == "Lead starting"


def test_verdict_to_ready():
    for best in (True, False, None):
        res = next_actor(st("ready", best=best), [], False, False)
        assert res == {"actor": "human", "text": "Waiting for you: Send back or Sign", "can_act": True}
        assert accepted(res, "ready") and discovery_next.accepts("send_back", "ready") and discovery_next.accepts("sign", "ready")


def test_the_lead_did_not_answer_hands_the_move_to_the_human():
    res = next_actor(st("verdict", silent=True), BOTH, False, False)
    assert res["actor"] == "human" and res["text"] == "Lead did not answer. Waiting for you: Send back or Sign"
    assert res["can_act"] and discovery_next.accepts("send_back", "verdict")


def test_an_agent_that_is_not_running_is_a_stuck_text_with_a_human_way_out():
    res = next_actor(st("challenge", ready=(True, True), challenged=(True, False)), ["analyst"], False, False)
    assert res["actor"] == "human" and res["text"].startswith("Stuck: the architect is not running") and res["can_act"]


@pytest.mark.parametrize("phase", ["design", "build"])
def test_after_discovery_nobody_acts_because_it_is_signed(phase):
    """In any later phase, whatever the old Discovery state or flags say: signed, nobody, nothing to do."""
    expect = {"actor": "signed", "text": "Signed. Discovery is done", "can_act": False}
    for stage, best, lead, gate in itertools.product(discovery_next.STAGES, (None, True, False), (False, True), (False, True)):
        assert next_actor(st(stage, best=best), BOTH, lead, gate, phase) == expect
    assert next_actor(st("ready"), [], False, False, "discovery")["actor"] == "human"  # in Discovery it is not signed


@pytest.mark.parametrize("phase", ["design", "build"])
def test_past_discovery_without_a_signature_is_nobody_with_a_reason_not_signed(phase):
    res = next_actor(st("ready"), BOTH, False, False, phase, signed=False)
    assert res == {"actor": "nobody", "text": "Nobody acts: the project moved past Discovery without a signature",
                   "can_act": False}
    assert next_actor(st("ready"), BOTH, False, False, phase, signed=True)["actor"] == "signed"


def test_a_gate_the_lead_decides_names_the_lead():
    res = next_actor(st("ready", best=True), [], False, True, gate_decider="lead")
    assert res == {"actor": "lead", "text": "Lead deciding the Discovery gate", "can_act": True}
    assert next_actor(st("ready", best=True), [], False, True)["actor"] == "human"


GATE_MODES = ("human", "lead", "reviewer", "auto")


def test_every_gate_mode_names_its_real_decider_and_only_the_human_is_you():
    for mode, stage, lead, live in itertools.product(GATE_MODES, discovery_next.STAGES, (False, True), (BOTH, [])):
        res = next_actor(st(stage), live, lead, True, gate_decider=mode)
        assert res["actor"] == mode and res["can_act"], (mode, stage, res)
        assert bool(re.search(r"\byou\b", res["text"], re.I)) == (mode == "human"), (mode, res)
        assert "Discovery gate" in res["text"]


def test_the_gate_modes_of_the_table_are_the_modes_the_approval_table_allows(flow):
    with flow.c.app.state.flow.conn() as c:
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'approval'").fetchone()[0]
    allowed = re.search(r"\n\s*mode TEXT NOT NULL CHECK \(mode IN \(([^)]*)\)", sql).group(1)
    assert tuple(m.strip("' ") for m in allowed.split(",")) == GATE_MODES
    assert set(GATE_MODES) <= set(discovery_next.GATE_DECIDERS)


@pytest.mark.parametrize("mode", GATE_MODES)
def test_the_view_names_the_decider_of_the_open_gate(flow, mode):
    complete(flow)
    project_state(flow, stage="ready", verdict=VERDICT, **DONE)
    a = flow.ok(flow.post("/discovery/sign"), 201)["approval"]
    with flow.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET mode = ? WHERE project_id = ? AND id = ?", (mode, PID, a["id"]))
        c.commit()
    n = nxt(flow)
    assert n["actor"] == mode and n["can_act"]
    assert bool(re.search(r"\byou\b", n["text"], re.I)) == (mode == "human")


def test_gate_open_waits_for_the_human_to_decide():
    res = next_actor(st("ready", best=True), [], False, True)
    assert res == {"actor": "human", "text": "Waiting for you: approve or reject the Discovery gate", "can_act": True}


def test_every_state_names_an_actor_that_can_act():
    flags = [False, True]
    seen = 0
    for stage, ready, chal, best, lead, silent, gate, live in itertools.product(
            discovery_next.STAGES, itertools.product(flags, flags), itertools.product(flags, flags), (None, True, False),
            flags, flags, flags, (BOTH, ["analyst"], ["architect"], [])):
        res = next_actor(st(stage, ready=ready, challenged=chal, best=best, silent=silent), live, lead, gate)
        seen += 1
        assert res["can_act"] or res["text"].startswith("Stuck"), (stage, ready, chal, best, lead, silent, gate, live, res)
        assert res["text"] and res["actor"] in ("human", "lead", "analyst", "architect", "both")
        if res["actor"] == "human":
            assert any(discovery_next.accepts(t, stage) for t in ACTIONS["human"])
        else:
            assert accepted(res, stage), (stage, res)
    assert seen == 5 * 4 * 4 * 3 * 2 * 2 * 2 * 4
    assert next_actor(st("ready", best=False), [], False, False)["text"] == "Waiting for you: Send back or Sign"


# the guards read the same table ----------------------------------------------------------------------------

@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


@pytest.fixture
def svc(flow, monkeypatch):
    """The flow service with what moshpit sends to agents recorded, and nothing started."""
    s = flow.c.app.state.flow
    s.sent, s.lead_texts = [], []

    async def deliver(pid, role, text, *, fresh=True, person=False):
        s.sent.append((role, text))

    async def ask_lead(pid, text):
        s.lead_texts.append(text)

    def bg(coro, what, pid):
        coro.close()

    monkeypatch.setattr(s, "_deliver", deliver)
    monkeypatch.setattr(s, "_ask_lead", ask_lead)
    monkeypatch.setattr(s, "_bg", bg)
    return s


def project_state(f, **fields):
    s = f.c.app.state.flow
    with s.conn() as c:
        p = s.project(c, PID)
        if fields:
            discovery.set_state(c, p, **fields)
        return discovery.state(c, p)


def complete(f):
    for k, v in {**BRIEF, **ARCH}.items():
        f.c.put(f.p + f"/discovery/sections/{k}", json={"text": v, "complete": True})


def nxt(f):
    return f.get("/discovery").json()["next"]


def test_a_guard_refuses_what_the_table_does_not_accept(flow, svc, monkeypatch):
    project_state(flow, stage="verdict")
    monkeypatch.setitem(ACCEPTS, "verdict_write", ("working",))
    with pytest.raises(GateError):
        flow.c.portal.call(svc.verdict_write, PID, "A-01", True, "s", [])
    monkeypatch.setitem(ACCEPTS, "challenge_write", ("ready",))
    with pytest.raises(GateError):
        flow.c.portal.call(svc.challenge_write, PID, "A-01", "analyst", "t", "ok")
    project_state(flow, stage="working")
    monkeypatch.setitem(ACCEPTS, "send_back", ())
    assert flow.post("/discovery/send-back", {"note": "x"}).status_code == 409


# the API and the buttons ----------------------------------------------------------------------------------

def test_the_api_view_names_the_actor_from_the_start(flow):
    assert nxt(flow) == {"actor": "human", "text": "Waiting for you: tell the analyst what you want to build", "can_act": True}


def test_first_message_not_started_to_working_shows_the_agents_working(flow):
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    flow.script.on["analyst"] = flow.script.on["architect"] = busy
    try:
        flow.ok(flow.post("/discovery/messages", {"text": "go"}), 202)
        n = flow.until(lambda: (x := nxt(flow))["text"] == "Analyst and architect working" and x, "both working")
        assert n["actor"] == "both" and n["can_act"]
    finally:
        release.set()


def test_ready_to_send_back_shows_the_agents_working_and_the_note_names_them(flow):
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    flow.script.on["analyst"] = flow.script.on["architect"] = busy
    try:
        project_state(flow, stage="ready", ba_ready=True, architect_ready=True, ba_challenged=True, architect_challenged=True,
                      verdict={"best": False, "summary": "s", "tradeoffs": []})
        assert nxt(flow)["text"] == "Waiting for you: Send back or Sign"
        flow.ok(flow.post("/discovery/send-back", {"note": "Fix the scope"}), 201)
        n = flow.until(lambda: (x := nxt(flow))["text"] == "Analyst and architect working" and x, "working again")
        assert n["can_act"]
        flow.until(lambda: len([1 for _, t in flow.script.calls if "Who acts next: Analyst and architect working." in t]) == 2,
                   "the note names who acts next")
    finally:
        release.set()


DONE = dict(ba_ready=True, architect_ready=True, ba_challenged=True, architect_challenged=True)
VERDICT = {"best": True, "summary": "s", "tradeoffs": []}


def test_sign_opens_the_gate_which_the_human_can_decide(flow):
    complete(flow)
    project_state(flow, stage="ready", verdict=VERDICT, **DONE)
    a = flow.ok(flow.post("/discovery/sign"), 201)["approval"]
    assert nxt(flow) == {"actor": "human", "text": "Waiting for you: approve or reject the Discovery gate", "can_act": True}
    flow.ok(flow.decide(a["id"], "approve"))
    assert flow.phase()["discovery"] == "done"
    d = flow.get("/discovery").json()
    assert d["next"] == {"actor": "signed", "text": "Signed. Discovery is done", "can_act": False}
    assert d["signed"]["kind"] == "human" and d["signed"]["by"] and d["signed"]["at"]
    assert flow.get("/next").json()["action"]["kind"] != "idle"


def test_a_project_that_is_not_signed_has_no_signer(flow):
    assert flow.get("/discovery").json()["signed"] is None


def test_gate_rejected_goes_back_to_working(flow):
    complete(flow)
    project_state(flow, stage="ready", verdict=VERDICT, **DONE)
    a = flow.ok(flow.post("/discovery/sign"), 201)["approval"]
    flow.ok(flow.decide(a["id"], "reject", note="Too big"))
    n = nxt(flow)
    assert flow.get("/discovery").json()["stage"] == "working"
    assert n["can_act"] and n["actor"] in ("both", "human")


# the lead did not answer ----------------------------------------------------------------------------------

def make_lead_busy(s, monkeypatch):
    async def busy(pid, run_id, text):
        raise RunError(409, "TURN_RUNNING", "busy")

    mgr = s.get_mgr()
    monkeypatch.setattr(mgr, "lead_runs", lambda pid=None: [(PID, "A-01.1")])
    monkeypatch.setattr(mgr, "send_message", busy)
    s.max_tries, s.poll_s = 3, 0.001


def test_ask_lead_giving_up_shows_lead_did_not_answer(flow, monkeypatch):
    s = flow.c.app.state.flow
    project_state(flow, stage="verdict", **DONE)
    make_lead_busy(s, monkeypatch)
    flow.c.portal.call(s._start_verdict, PID)
    assert project_state(flow)["lead_silent"] is True
    n = nxt(flow)
    assert n == {"actor": "human", "text": "Lead did not answer. Waiting for you: Send back or Sign", "can_act": True}
    (row,) = [e for e in flow.get("/audit").json()["items"] if e["action"] == "lead did not answer"]
    assert (row["actor_type"], row["actor_id"]) == ("moshpit", "moshpit")


def test_a_verdict_asked_of_a_stopped_lead_waits_for_the_human(flow):
    s = flow.c.app.state.flow
    project_state(flow, stage="verdict", **DONE)
    flow.c.post("/v1/stop-all")
    flow.c.portal.call(s._start_verdict, PID)
    assert project_state(flow)["lead_silent"] is True and nxt(flow)["actor"] == "human"


def silent_verdict(f):
    project_state(f, stage="verdict", verdict=None, lead_silent=True, **DONE)
    assert nxt(f)["text"].startswith("Lead did not answer")


def test_the_verdict_landing_clears_lead_did_not_answer(flow, svc):
    silent_verdict(flow)
    flow.c.portal.call(svc.verdict_write, PID, "A-01", True, "good", [])
    assert project_state(flow)["lead_silent"] is False
    assert nxt(flow)["text"] == "Waiting for you: Send back or Sign"


def test_send_back_clears_lead_did_not_answer(flow, svc):
    silent_verdict(flow)
    flow.ok(flow.post("/discovery/send-back", {"note": "again"}), 201)
    assert project_state(flow)["lead_silent"] is False and not nxt(flow)["text"].startswith("Lead did not answer")


def test_a_rejected_gate_clears_lead_did_not_answer(flow, svc):
    complete(flow)
    project_state(flow, stage="ready", verdict=VERDICT, **DONE)
    a = flow.ok(flow.post("/discovery/sign"), 201)["approval"]
    project_state(flow, lead_silent=True)
    flow.ok(flow.decide(a["id"], "reject", note="no"))
    assert project_state(flow)["lead_silent"] is False


def test_a_new_verdict_round_clears_lead_did_not_answer(flow, svc):
    silent_verdict(flow)
    flow.c.portal.call(svc._start_verdict, PID)
    assert project_state(flow)["lead_silent"] is False and nxt(flow)["text"] != "Lead did not answer"


# the line in what agents are told -------------------------------------------------------------------------

def test_discovery_ready_reply_names_who_acts_next(flow, svc):
    complete(flow)
    project_state(flow, stage="working")
    reply = flow.c.portal.call(svc.discovery_ready, PID, "A-01", "analyst", "done")
    assert reply.endswith("Who acts next: Stuck: the architect is not running. Waiting for you: Send back or Sign.")


def test_discovery_ready_reply_when_both_are_ready_names_the_challenge(flow, svc):
    complete(flow)
    project_state(flow, stage="working", architect_ready=True)
    reply = flow.c.portal.call(svc.discovery_ready, PID, "A-01", "analyst", "done")
    assert reply.endswith("Who acts next: Analyst and architect challenging.")


def test_challenge_write_replies_name_who_acts_next(flow, svc):
    project_state(flow, stage="challenge", ba_ready=True, architect_ready=True)
    first = flow.c.portal.call(svc.challenge_write, PID, "A-01", "analyst", "text", "ok")
    assert first.endswith("Who acts next: Stuck: the architect is not running. Waiting for you: Send back or Sign.")
    last = flow.c.portal.call(svc.challenge_write, PID, "A-02", "architect", "text", "ok")
    assert last.endswith("Who acts next: Lead judging.")


def test_challenge_prompt_names_who_acts_next(flow, svc):
    project_state(flow, stage="challenge", ba_ready=True, architect_ready=True)
    with svc.conn() as c:
        text = svc.challenge_prompt(c, svc.project(c, PID), "analyst")
    assert text.endswith("Who acts next: Analyst and architect challenging.")


def test_start_verdict_texts_name_the_lead(flow, svc):
    complete(flow)
    project_state(flow, stage="challenge", **DONE)
    flow.c.portal.call(svc.challenge_write, PID, "A-01", "analyst", "a", "ok")
    flow.c.portal.call(svc.challenge_write, PID, "A-02", "architect", "b", "ok")
    svc.sent.clear()
    flow.c.portal.call(svc._start_verdict, PID)
    assert sorted(r for r, _ in svc.sent) == BOTH
    for _, text in svc.sent:
        assert text.endswith("Who acts next: Lead judging.")
    assert len(svc.lead_texts) == 1 and svc.lead_texts[0].endswith("Who acts next: Lead judging.")


def test_verdict_write_reply_names_the_human(flow, svc):
    project_state(flow, stage="verdict", **DONE)
    reply = flow.c.portal.call(svc.verdict_write, PID, "A-01", True, "good", [])
    assert reply.endswith("Who acts next: Waiting for you: Send back or Sign.")


def test_verdict_write_reply_names_the_lead_in_autonomous_mode(flow, svc):
    complete(flow)
    with svc.conn() as c:  # with the autonomous flow on, the gate waits for the estimate too
        discovery.write_estimate(c, svc.bus, svc.project(c, PID), ESTIMATE, actor_type="agent", actor_id="A-02")
    assert flow.c.put(flow.p + "/autonomy", json={"autonomy": "autonomous"}).status_code == 200
    project_state(flow, stage="verdict", **DONE)
    reply = flow.c.portal.call(svc.verdict_write, PID, "A-01", True, "good", [])
    assert flow.approvals("phase") and reply.endswith("Who acts next: Lead deciding the Discovery gate.")
    assert nxt(flow)["actor"] == "lead"


def test_verdict_write_reply_names_the_human_when_the_lead_could_not_sign(flow, svc):
    """Autonomous, but the documents are incomplete so no gate was raised: the human has the move."""
    assert flow.c.put(flow.p + "/autonomy", json={"autonomy": "autonomous"}).status_code == 200
    project_state(flow, stage="verdict", **DONE)
    reply = flow.c.portal.call(svc.verdict_write, PID, "A-01", True, "good", [])
    assert not flow.approvals("phase") and reply.endswith("Who acts next: Waiting for you: Send back or Sign.")


def test_a_lost_fix_note_matters_only_while_that_role_writes():
    """In the challenge the role has been heard from again: the line does not say that it never got the note."""
    state = st("challenge", ready=(True, True))
    out = next_actor(state, BOTH, False, False, fix_round=1, lost=frozenset({"analyst"}))
    assert out["text"] == "Fix round 1: Analyst and architect challenging"


def test_a_project_past_discovery_without_a_signed_gate_is_nobody(flow):
    with flow.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (PID,))
        c.commit()
    d = flow.get("/discovery").json()
    assert d["next"]["actor"] == "nobody" and d["signed"] is None
    assert "signature" in d["next"]["text"]


class FakeMgr:
    """The run manager as far as Discovery looks: live runs with a role and a handle, and the lead's runs."""

    def __init__(self):
        self.live, self.queue = {}, []

    def start(self, role, handle=True, lead=False):
        self.live[(PID, f"{role}.1")] = type("L", (), {"role_id": role, "handle": object() if handle else None, "lead": lead})()

    def end(self, role):
        self.live.pop((PID, f"{role}.1"))

    def lead_runs(self, pid=None):
        return [k for k, v in self.live.items() if v.lead]

    def lead_coming(self, pid):
        return False  # no lead start waits

    def active_task_ids(self, pid):
        return set()  # Discovery runs belong to no task

    def busy_agents(self, pid):
        return {aid for p, aid in self.live if p == pid}
    def stale_agents(self, c, pid):
        return set()  # every run it holds is live


def test_next_action_and_the_discovery_view_agree_while_runs_start_and_end(flow, monkeypatch):
    from moshpit.flow import next_action

    s = flow.c.app.state.flow
    mgr = FakeMgr()
    monkeypatch.setattr(s, "get_mgr", lambda: mgr)
    project_state(flow, stage="working")

    def both():
        with s.conn() as c:
            view = s.discovery_next(c, PID)["text"]
            card = next_action.compute(c, PID, mgr)["action"]["title"]
        return view, card

    assert both()[0] == both()[1] == "Stuck: the analyst and architect are not running. Waiting for you: Send back or Sign"
    mgr.start("analyst", handle=False)  # starting: no handle yet, not live for either view
    assert both()[0] == both()[1] and both()[0].startswith("Stuck")
    mgr.start("analyst")
    mgr.start("architect")
    assert both() == ("Analyst and architect working",) * 2
    mgr.end("architect")
    assert both()[0] == both()[1] and both()[0].startswith("Stuck: the architect is not running")
    mgr.end("analyst")
    assert both()[0] == both()[1] and both()[0].startswith("Stuck")


def test_the_reject_note_names_who_acts_next(flow, svc):
    project_state(flow, stage="working")
    flow.c.portal.call(svc._reject_notice, PID, "Fix it")
    assert sorted(r for r, _ in svc.sent) == BOTH
    for _, text in svc.sent:
        assert "Fix it" in text and text.endswith("Who acts next: Analyst and architect working.")


# Your move ------------------------------------------------------------------------------------------------

def test_your_move_in_challenge_and_verdict_no_longer_says_reply_in_the_chat(flow):
    project_state(flow, stage="challenge", ba_ready=True, architect_ready=True)
    act = flow.get("/next").json()["action"]
    assert "Reply in the Discovery chat" not in act["title"] and act["title"].startswith("Stuck: the analyst and architect")
    project_state(flow, stage="verdict", **DONE)
    assert flow.get("/next").json()["action"]["title"] == "Lead starting"
    project_state(flow, lead_silent=True)
    act = flow.get("/next").json()["action"]
    assert act["title"] == "Lead did not answer. Waiting for you: Send back or Sign" and act["screen"] == "discovery"
