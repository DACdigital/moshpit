"""A task that the lead's escalation parked goes back to work when the question is answered, whether its builder is
still live or has ended. A stuck task that nothing asks about can be started again by a person, and in an autonomous
project by the lead."""

import threading

import pytest

from moshpit import audit, digest, stops
from moshpit.flow import retry
from moshpit.gates import approvals, tasks
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.flow_env import GOOD_ADD, PLAN, commit_in
from tests.waiting import hold_open

PID = "demo"
QUESTION = "The merge gate rejects my edit to the usage test. What now?"


@pytest.fixture
def f(build_api):
    client, flow = build_api()
    with client:
        yield flow


def _svc(f):
    return f.c.app.state.flow


def _asking_builder(asked: list, release: threading.Event | None = None):
    """Asks a blocking question and ends its turn; told the answer, it commits and reports done. With `release` its
    run fails once that is set, so it is gone before the answer."""

    async def fn(client, text, tools):
        if asked:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
            await tools.done("implemented", [])
            return
        asked.append(text)
        await tools.ask_po(QUESTION, "usage test", ["keep", "restore"], "restore", True, "how")
        if release:
            await hold_open(release)
            raise RuntimeError("the builder's process ended")

    return fn


def _park(f, release=None):
    """Start the builder, let it ask, and have the lead escalate: the task is parked as stuck."""
    asked: list = []
    f.script.on["backend-dev"] = _asking_builder(asked, release)
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    with _svc(f).conn() as c:
        set_autonomy(c, _svc(f).bus, PID, "autonomous", actor_id="alex")
    f.ok(f.post("/build/dispatch"))
    aid = f.until(lambda: f.approvals("question"), "the question")[0]["id"]
    with _svc(f).conn() as c:
        approvals.escalate(c, _svc(f).bus, PID, aid, decider_id="A-01", note="Only the person can allow this.")
    assert f.task(tid)["status"] == "stuck"
    return tid, aid


def _answer(f, aid):
    f.ok(f.decide(aid, "answer", answer="Restore the test from main."))


def _reviewed(f, tid):
    """The builder's done was taken: the task is in review and a reviewer started on it."""
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'started review' AND object_id = ?", tid),
            "the work went on to its review")


def _events(f, event):
    return f.sql("SELECT COUNT(*) AS n FROM run_event WHERE payload LIKE ?", f'%"{event}"%')[0]["n"]


def _starts(f, monkeypatch) -> list:
    """The starts the flow queues from now on."""
    queued: list = []
    monkeypatch.setattr(_svc(f), "queue_start", lambda *a: queued.append(a))
    return queued


def test_done_works_after_the_question_that_parked_a_live_builder_is_answered(f, monkeypatch):
    tid, aid = _park(f)
    queued = _starts(f, monkeypatch)
    _answer(f, aid)
    _reviewed(f, tid)
    assert _events(f, "task_not_moved") == 0 and not queued


def test_a_builder_that_ended_while_parked_is_started_again_with_the_answer(f):
    release = threading.Event()
    tid, aid = _park(f, release)
    release.set()
    f.until(lambda: not _svc(f).get_mgr().active_task_ids(PID), "the builder's run ended")
    _answer(f, aid)
    text = f.until(lambda: [t for r, t in f.script.calls if r == "backend-dev" and "Restore the test from main" in t],
                   "a new builder run that has the answer")[0]
    assert tid in text
    _reviewed(f, tid)


def test_a_builder_that_is_still_live_gets_no_second_start(f, monkeypatch):
    release = threading.Event()
    tid, aid = _park(f, release)
    queued = _starts(f, monkeypatch)
    _answer(f, aid)
    f.c.portal.call(_svc(f)._resume_unparked, PID, f.sql("SELECT * FROM approval WHERE id = ?", aid)[0]
                    | {"payload": {"question": QUESTION}})
    assert f.task(tid)["status"] == "building" and not queued
    release.set()

def test_an_answer_leaves_a_task_parked_while_another_escalated_question_is_open(f):
    release = threading.Event()
    tid, aid = _park(f, release)
    with _svc(f).conn() as c:
        role = f.task(tid)["role_id"]
        other = approvals.raise_gate(c, _svc(f).bus, PID, "question", "second", agent_id=f.task(tid)["agent_id"],
                                     role=role, task_id=tid, payload={"question": "And this?", "kind": "how"})
        approvals.escalate(c, _svc(f).bus, PID, other.approval["id"], decider_id="A-01", note="Also the person's.")
    release.set()
    _answer(f, aid)
    assert f.task(tid)["status"] == "stuck"


def test_a_parked_review_goes_back_to_review(f):
    tid = _leave_stuck(f, frm="review", via="api", note="x")
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = 'review' WHERE project_id = ? AND id = ?", (PID, tid))
        set_autonomy(c, _svc(f).bus, PID, "autonomous", actor_id="alex")
        aid = approvals.raise_gate(c, _svc(f).bus, PID, "question", "Q", task_id=tid, agent_id="A-05", role="backend-dev",
                                   payload={"question": "And?", "kind": "how"}).approval["id"]
        approvals.escalate(c, _svc(f).bus, PID, aid, decider_id="A-01", note="The person's.")
        approvals.decide(c, _svc(f).bus, PID, aid, "answer", decider_kind="human", decider_id="po", answer="yes")
    assert f.task(tid)["status"] == "review"


def test_an_answer_does_not_take_back_a_task_whose_work_is_stopped(f, monkeypatch):
    release = threading.Event()
    tid, aid = _park(f, release)
    monkeypatch.setattr(stops, "work_stopped_at", lambda c, pid, work: "2026-01-01T00:00:00+00:00")
    _answer(f, aid)
    assert f.task(tid)["status"] == "stuck"
    release.set()
    f.until(lambda: not _svc(f).get_mgr().active_task_ids(PID), "the builder's run ended")
    r = f.post(f"/tasks/{tid}/restart")
    assert r.status_code == 409 and r.json()["error"]["code"] == stops.STOPPED


@pytest.mark.parametrize("frm,stuck_by", [("building", "moshpit"), ("building", None)])
def test_another_decision_does_not_start_or_move_a_task(f, monkeypatch, frm, stuck_by):
    tid = _leave_stuck(f, via=stuck_by or "gate", note="x", frm=frm)
    with _svc(f).conn() as c:
        if not stuck_by:  # not stuck at all: building, with no run
            tasks.apply_transition(c, PID, tid, "building", actor_type="human", actor_id="po")
            c.commit()
        queued = _starts(f, monkeypatch)
        aid = approvals.raise_gate(c, _svc(f).bus, PID, "question", "Q", task_id=tid, agent_id="A-05", role="backend-dev",
                                   payload={"question": "And?", "kind": "how"}).approval["id"]
    _answer(f, aid)
    f.c.portal.call(_svc(f)._resume_unparked, PID, f.sql("SELECT * FROM approval WHERE id = ?", aid)[0])
    assert f.task(tid)["status"] == ("stuck" if stuck_by else "building") and not queued


# the state an older moshpit left behind ------------------------------------------------------------------------


def _leave_stuck(f, via="gate", note="escalated AP-1", frm="building"):
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = ? WHERE project_id = ? AND id = ?", (frm, PID, tid))
        tasks.apply_transition(c, PID, tid, "stuck", actor_type="agent", actor_id="A-01", note=note, via=via)
        c.commit()
    return tid


def test_home_offers_to_start_a_stuck_task_that_nothing_asks_about_and_the_button_starts_it(f):
    f.script.on["backend-dev"] = _asking_builder(["asked before"])
    tid = _leave_stuck(f)
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and card["restart_task"] == tid
    f.ok(f.post(f"/tasks/{tid}/restart"))
    _reviewed(f, tid)


def test_a_task_with_an_open_question_is_not_offered_and_not_restarted(f):
    release = threading.Event()
    tid, _ = _park(f, release)
    release.set()
    assert f.get("/next").json()["action"].get("restart_task") is None
    r = f.post(f"/tasks/{tid}/restart")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_RESTARTABLE"


@pytest.mark.parametrize("autonomy", ["autonomous", "supervised"])
def test_the_lead_may_start_it_again_only_in_an_autonomous_project(f, autonomy):
    tid = _leave_stuck(f)
    with _svc(f).conn() as c:
        set_autonomy(c, _svc(f).bus, PID, autonomy, actor_id="alex")

    async def lead():
        await _svc(f).restart_stopped(PID, tid, actor_id="A-01")

    if autonomy == "autonomous":
        f.c.portal.call(lead)
        assert f.task(tid)["status"] != "stuck"
    else:
        with pytest.raises(GateError):
            f.c.portal.call(lead)
        assert f.task(tid)["status"] == "stuck"


@pytest.mark.parametrize("via", ["review step", stops.VIA])
def test_a_task_with_its_own_way_on_is_not_offered(f, via):
    tid = _leave_stuck(f, via=via, note="x", frm="review")
    assert f.get("/next").json()["action"].get("restart_task") is None
    assert f.post(f"/tasks/{tid}/restart").status_code == 409


def test_the_lead_does_not_restart_after_a_credential_in_a_commit(f):
    tid = _leave_stuck(f, via="credential", note="x")
    with _svc(f).conn() as c:
        assert retry.restartable(c, PID, tid) and not retry.lead_may_restart(c, PID, tid)


def test_the_lead_restarts_a_task_at_most_twice(f):
    tid = _leave_stuck(f)
    with _svc(f).conn() as c:
        for n in range(retry.LEAD_CAP):
            assert retry.lead_may_restart(c, PID, tid), n
            tasks.apply_transition(c, PID, tid, "ready", actor_type="agent", actor_id="A-01")
            audit.record(c, PID, retry.RESTARTED, "task", tid, {}, actor_type="agent", actor_id="A-01")
            tasks.apply_transition(c, PID, tid, "building", actor_type="agent", actor_id="A-05")
            tasks.apply_transition(c, PID, tid, "stuck", actor_type="moshpit", actor_id="moshpit")
        assert not retry.lead_may_restart(c, PID, tid)


def test_a_task_that_a_run_works_on_is_neither_offered_nor_restarted(f, monkeypatch):
    tid = _leave_stuck(f)
    monkeypatch.setattr(_svc(f).get_mgr(), "active_task_ids", lambda pid: {tid})
    assert f.get("/next").json()["action"].get("restart_task") is None
    assert f.post(f"/tasks/{tid}/restart").status_code == 409
    with _svc(f).conn() as c:
        set_autonomy(c, _svc(f).bus, PID, "autonomous", actor_id="alex")

    async def lead():
        await _svc(f).restart_stopped(PID, tid, actor_id="A-01")

    with pytest.raises(GateError):
        f.c.portal.call(lead)


def test_a_restart_that_cannot_start_leaves_the_task_ready(f, monkeypatch):
    tid = _leave_stuck(f)

    async def refused(pid, t, agent_id=None):
        raise GateError(409, "NO_AGENT", "no agent is free")

    monkeypatch.setattr(_svc(f), "assign", refused)
    f.ok(f.post(f"/tasks/{tid}/restart"))
    assert f.task(tid)["status"] == "ready"


def test_the_digest_tells_an_autonomous_lead_which_stuck_task_it_may_start(f):
    _leave_stuck(f)
    hint = "moshpit_task_restart starts it again"
    with _svc(f).conn() as c:
        assert hint not in digest.build_digest(c, PID)
        set_autonomy(c, _svc(f).bus, PID, "autonomous", actor_id="alex")
        assert hint in digest.build_digest(c, PID)
