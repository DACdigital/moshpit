"""Retry review: a task whose review step failed can be sent through the step again, by the human (card button, route)
or by the lead (one tool, a task id only). Anything else is refused, and the lead is capped."""

import re
import threading

import pytest

from moshpit import db
from moshpit.db import new_uid
from moshpit.gates import approvals, tasks
from moshpit.workers.mcp import LEAD_TOOLS, build_tools, tool_names
from tests.flow_env import GOOD_ADD, PLAN, builder
from tests.waiting import hold_open

PID = "demo"


@pytest.fixture
def f(build_api):
    client, flow = build_api()
    with client:
        yield flow


def _first_task(f):
    return f.plan_and_approve_specs(PLAN)[0]  # the task waits in ready: nothing runs


def _svc(f):
    return f.c.app.state.flow


def _stick(f, tid, via="review step", note="The step failed.", frm="review"):
    """Put the task in stuck the way a cause would, without running anything."""
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = ? WHERE project_id = ? AND id = ?", (frm, PID, tid))
        tasks.apply_transition(c, PID, tid, "stuck", actor_type="moshpit", actor_id="moshpit", note=note, via=via)
        c.commit()


def _retry(f, tid, **body):
    return f.post(f"/tasks/{tid}/retry-review", body or None)


def _count(f, action, tid=None):
    q, args = "SELECT COUNT(*) AS n FROM audit_event WHERE action = ?", [action]
    if tid:
        q, args = q + " AND object_id = ?", [action, tid]
    return f.sql(q, *args)[0]["n"]


@pytest.fixture
def stepless(f, monkeypatch):
    """The step after the retry does nothing: these tests look at the guards, not at the tests and the reviewer."""
    ran = []

    async def nothing(pid, tid):
        ran.append(tid)

    monkeypatch.setattr(_svc(f), "_check_and_review", nothing)
    return ran


# the real step ------------------------------------------------------------------------------------------------

def test_a_retry_after_setting_the_test_command_runs_the_review_step_again(f):
    good = f.sql("SELECT test_command FROM project WHERE id = 'demo'")[0]["test_command"]
    with _svc(f).conn() as c:
        c.execute("UPDATE project SET test_command = NULL WHERE id = 'demo'")
        c.commit()
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = _first_task(f)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    runs_before = _count(f, "ran tests", tid)
    with _svc(f).conn() as c:
        c.execute("UPDATE project SET test_command = ? WHERE id = 'demo'", (good,))
        c.commit()
    out = f.ok(_retry(f, tid))
    assert out["task"] == tid
    f.until(lambda: _count(f, "ran tests", tid) > runs_before, "the tests ran again")
    f.until(lambda: f.task(tid)["status"] != "stuck", "the task left stuck")
    assert _count(f, "review retried", tid) == 1
    assert f.get("/next").json()["action"]["kind"] != "stuck"


def test_a_retry_with_the_test_command_still_missing_keeps_the_task_stuck_with_the_same_card(f):
    with _svc(f).conn() as c:
        c.execute("UPDATE project SET test_command = NULL WHERE id = 'demo'")
        c.commit()
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = _first_task(f)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_TEST_COMMAND"
    assert "Set test_command in project.yaml" in r.json()["error"]["message"]
    assert f.task(tid)["status"] == "stuck" and f.get("/next").json()["action"]["detail"] == card["detail"]
    assert _count(f, "review retried", tid) == 0


def test_a_step_that_is_refused_on_retry_goes_back_through_the_failed_step_helper(f, monkeypatch):
    tid = _first_task(f)
    _stick(f, tid)
    before = _count(f, "review step failed", tid)

    async def refused(pid, t):
        from moshpit.gates.errors import GateError
        raise GateError(409, "AGENT_BUSY", "no reviewer is free")  # raised, not queued: the helper must catch it

    monkeypatch.setattr(_svc(f), "_check_and_review", refused)
    f.ok(_retry(f, tid))
    f.until(lambda: _count(f, "review step failed", tid) == before + 1 and f.task(tid)["status"] == "stuck",
            "stuck again with the cause")
    assert "AGENT_BUSY" in f.get("/next").json()["action"]["detail"] or "no reviewer" in f.get("/next").json()["action"]["detail"]


def test_the_card_does_not_call_the_task_stalled_while_its_retry_step_runs(f, monkeypatch):
    """The retry moves the task on, and its step has not registered a run yet: no run, no queued start, no open gate,
    no check running. That is what the Stalled panel reads as "no review is running", so the card offered the task
    back as stalled while moshpit was working on it. The step is held exactly in that window, which tests the
    ordering and not a timing."""
    tid = _first_task(f)
    _stick(f, tid)
    release, entered = threading.Event(), []

    async def held(pid, t, auto=False):
        entered.append(t)
        await hold_open(release)
        return {"passed": False, "results": []}  # the step ends without a review: the task waits in review

    monkeypatch.setattr(_svc(f), "run_checks", held)
    f.ok(_retry(f, tid))
    f.until(lambda: entered == [tid], "the review step started")
    assert f.task(tid)["status"] == "review"
    assert f.get("/next").json()["action"]["kind"] != "stuck"
    release.set()
    f.until(lambda: f.get("/next").json()["action"]["kind"] == "stuck",  # the step let go: now it is listed again
            "the task is offered once more when nothing moves it on")


def test_a_retry_step_that_raises_lets_go_of_the_task(f, monkeypatch):
    """The in flight mark is a count the step must release, also when it raises: a task left marked is never listed by
    the Stalled panel again, which hides the next real stall. The step is held first, so the raise lands while the task
    is moving on and the mark is all that covers it. A stuck task is listed whatever covers it, so the card cannot show
    a leak; the only place to see the mark is the record the panel reads."""
    tid = _first_task(f)
    _stick(f, tid)
    release, entered = threading.Event(), []

    async def held_then_raise(pid, t, auto=False):
        entered.append(t)
        await hold_open(release)
        raise RuntimeError("the reviewer could not start")

    monkeypatch.setattr(_svc(f), "run_checks", held_then_raise)
    f.ok(_retry(f, tid))
    f.until(lambda: entered == [tid], "the review step started")
    assert f.get("/next").json()["action"]["kind"] != "stuck"
    release.set()
    f.wait_task(tid, "stuck")
    assert f.get("/next").json()["action"]["kind"] == "stuck"
    f.until(lambda: not _svc(f).inflight, "the step let go of the task")


# what a retry accepts -------------------------------------------------------------------------------------------

def test_only_a_review_step_stuck_task_is_retried_and_every_other_cause_is_refused(f, stepless):
    tid = _first_task(f)
    _stick(f, tid, via="review step")
    f.ok(_retry(f, tid))
    assert stepless == [tid]
    for via in ("builder restart", "api", "gate", "idle nudge"):
        _stick(f, tid, via=via, frm="building")
        r = _retry(f, tid)
        assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_STUCK_REVIEW", via
        assert f.task(tid)["status"] == "stuck", via
    assert stepless == [tid]  # nothing ran for the refused causes


def test_a_builder_that_could_not_be_restarted_is_refused_through_the_real_helper(f, stepless):
    """The start queue gives up on a builder restart through the same helper as a failed review step; its cause is
    its own, and the retry (and its card button) must not treat it as a review step."""
    tid = _first_task(f)
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = 'building' WHERE project_id = ? AND id = ?", (PID, tid))
        c.commit()
    f.c.portal.call(lambda: _svc(f).review_step_failed(PID, tid, "NO_AGENT", "no builder is free", kind="builder_restart"))
    assert f.task(tid)["status"] == "stuck" and _count(f, "builder restart failed", tid) == 1
    assert "retry_task" not in f.get("/next").json()["action"]
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_STUCK_REVIEW"
    assert f.task(tid)["status"] == "stuck" and not stepless


def test_a_review_step_that_failed_through_the_real_helper_is_retried(f, stepless):
    tid = _first_task(f)
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = 'review' WHERE project_id = ? AND id = ?", (PID, tid))
        c.commit()
    f.c.portal.call(lambda: _svc(f).review_step_failed(PID, tid, "NO_AGENT", "no reviewer is free"))
    assert f.get("/next").json()["action"].get("retry_task") == tid
    f.ok(_retry(f, tid))
    assert stepless == [tid]


def test_a_task_stuck_by_hand_is_refused(f, stepless):
    tid = _first_task(f)
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = 'building' WHERE project_id = ? AND id = ?", (PID, tid))
        c.commit()
    f.ok(f.post(f"/tasks/{tid}/transition", {"to": "stuck", "note": "I paused it"}))
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_STUCK_REVIEW"


@pytest.mark.parametrize("status", ["ready", "building", "done", "cancelled"])
def test_a_task_that_is_not_stuck_is_refused(f, stepless, status):
    tid = _first_task(f)
    with _svc(f).conn() as c:
        c.execute("UPDATE task SET status = ? WHERE project_id = ? AND id = ?", (status, PID, tid))
        c.commit()
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_STUCK_REVIEW"
    assert f.task(tid)["status"] == status and not stepless


def test_a_review_that_is_already_running_is_refused_with_its_own_code(f, stepless):
    tid = _first_task(f)
    _stick(f, tid)
    f.ok(_retry(f, tid))  # the task is back in review
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_RUNNING"
    assert stepless == [tid]


def test_an_unknown_task_is_a_404(f, stepless):
    assert _retry(f, "T-999").status_code == 404


def test_the_body_never_reaches_a_shell(f, stepless, tmp_path):
    """The route takes the task id from the path. A body that names a command is ignored."""
    tid = _first_task(f)
    _stick(f, tid)
    marker = tmp_path / "ran"
    f.ok(_retry(f, tid, test_command=f"touch {marker}", command=f"touch {marker}"))
    assert not marker.exists()
    assert f.sql("SELECT test_command FROM project WHERE id = 'demo'")[0]["test_command"] != f"touch {marker}"


# the task and its gate move together ------------------------------------------------------------------------------

def _agent(f, role):
    aid = f"a-{role}"
    with _svc(f).conn() as c:
        c.execute("INSERT INTO agent (project_id, id, uid, role_id, stage_name, def_status, created_by, created_at)"
                  " VALUES (?,?,?,?,?,?,?,?)", (PID, aid, new_uid(), role, role, "active", "test", db.now()))
        c.commit()
    return aid


def _stuck_gate(f, tid, role, **payload):
    """An open stuck gate on the task, raised by an agent of this role."""
    aid = _agent(f, role)
    with _svc(f).conn() as c:
        res = approvals.raise_gate(c, None, PID, "stuck", f"{role} gate", task_id=tid, agent_id=aid, role=role,
                                   payload=payload)
        c.commit()
    return res.approval["id"]


def _status(f, gid):
    return f.sql("SELECT status FROM approval WHERE project_id = ? AND id = ?", PID, gid)[0]["status"]


def _lead_or_human(f, who, tid):
    if who == "lead":
        assert _lead_retry(f, tid) is None
    else:
        f.ok(_retry(f, tid))


def test_a_retry_closes_the_open_stuck_gate_of_the_task_in_the_same_step(f, stepless):
    tid = _first_task(f)
    _stuck_gate(f, tid, "reviewer", reason="ended without done")
    _stick(f, tid)
    assert any(a["task_id"] == tid for a in f.approvals("stuck"))
    f.ok(_retry(f, tid))
    assert not [a for a in f.approvals("stuck") if a["task_id"] == tid]
    assert f.task(tid)["status"] == "review"


def test_checks_running_on_a_task_that_is_not_in_review_also_refuse_a_retry(f, stepless):
    """The checks of the first run can still be going while the task is already stuck: a second step must not start."""
    tid = _first_task(f)
    _stick(f, tid)
    _svc(f).checking[(PID, tid)] = "tests"
    r = _retry(f, tid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_RUNNING"
    assert f.task(tid)["status"] == "stuck" and not stepless


@pytest.mark.parametrize("who", ["lead", "human"])
@pytest.mark.parametrize("case, role, payload, closed", [
    ("the reviewer's own stuck gate", "reviewer", {"reason": "ended without done"}, True),
    ("a builder's question", "backend-dev", {"question": "which table?"}, False),
    ("a reviewer's question", "reviewer", {"question": "which table?"}, False),
    ("a reviewer's AskUserQuestion", "reviewer", {"questions": [{"question": "which table?"}]}, False),
    ("a builder's stuck gate", "backend-dev", {"reason": "ended without done"}, False),
])
def test_a_retry_closes_only_the_stuck_gates_the_review_step_raised(f, stepless, who, case, role, payload, closed):
    """The review step's own gate closes; a question or a builder's gate is not the retry's to close, for the lead
    (who may not withdraw) and for the human alike."""
    tid = _first_task(f)
    gid = _stuck_gate(f, tid, role, **payload)
    _stick(f, tid)
    _lead_or_human(f, who, tid)
    assert _status(f, gid) == ("withdrawn" if closed else "open"), case


@pytest.mark.parametrize("who", ["lead", "human"])
def test_a_retry_publishes_every_gate_it_withdraws(f, stepless, who):
    tid = _first_task(f)
    gid = _stuck_gate(f, tid, "reviewer", reason="ended without done")
    _stick(f, tid)
    seen = []
    publish = _svc(f).bus.publish
    _svc(f).bus.publish = lambda ev: (seen.append(ev), publish(ev))[1]
    _lead_or_human(f, who, tid)
    assert [(e["event"], e["approval_id"], e["status"]) for e in seen if e.get("kind") == "approval"] == [
        ("decided", gid, "withdrawn")]


def test_the_worktree_a_run_start_creates_does_not_reset_the_lead_cap(f, stepless):
    """The run start writes a task row (created worktree) for moshpit: it is not a person acting on the task."""
    tid = _first_task(f)
    for _ in range(2):
        _stick(f, tid)
        assert _lead_retry(f, tid) is None
    svc = _svc(f)
    with svc.conn() as c:
        svc.get_mgr()._make_worktree(c, svc.project(c, PID), tasks.get(c, PID, tid), "a-builder")
    assert _count(f, "created worktree", tid) == 1
    _stick(f, tid)
    assert _lead_retry(f, tid) == "RETRY_LIMIT"


def test_the_card_offers_the_retry_only_for_a_review_step_cause(f, stepless):
    tid = _first_task(f)
    _stick(f, tid, via="review step")
    assert f.get("/next").json()["action"].get("retry_task") == tid
    _stick(f, tid, via="api", frm="building")
    assert "retry_task" not in f.get("/next").json()["action"]


# the lead's tool: a task id, a cap, and nothing else ---------------------------------------------------------------

def _lead_retry(f, tid):
    """What the lead tool does: the service function with by='lead'. Returns the error code or None."""
    from moshpit.gates.errors import GateError
    try:
        f.c.portal.call(lambda: _svc(f).retry_review(PID, tid, by="lead", actor_id="lead-1"))
    except GateError as e:
        return e.code
    return None


def test_the_lead_may_retry_twice_then_the_card_stays_for_the_human(f, stepless):
    tid = _first_task(f)
    for _ in range(2):
        _stick(f, tid)
        assert _lead_retry(f, tid) is None
    _stick(f, tid)
    assert _lead_retry(f, tid) == "RETRY_LIMIT"
    assert f.task(tid)["status"] == "stuck" and f.get("/next").json()["action"]["kind"] == "stuck"


def test_a_human_retry_has_no_cap_and_gives_the_lead_two_more(f, stepless):
    tid = _first_task(f)
    for _ in range(2):
        _stick(f, tid)
        assert _lead_retry(f, tid) is None
    for _ in range(3):  # the human is never capped
        _stick(f, tid)
        f.ok(_retry(f, tid))
    _stick(f, tid)
    assert _lead_retry(f, tid) is None  # the human acted since the lead's last two


def test_the_cap_counts_per_task(f, stepless):
    tid = _first_task(f)
    with _svc(f).conn() as c:  # a second task, made by hand: the cap must not be shared
        c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at) "
                  "SELECT project_id, 'T-99', 'uid-t99', phase_id, title, status, 'b-t99', created_by, created_at "
                  "FROM task WHERE id = ?", (tid,))
        c.commit()
    for _ in range(2):
        _stick(f, tid)
        assert _lead_retry(f, tid) is None
    _stick(f, "T-99")
    assert _lead_retry(f, "T-99") is None


def test_the_lead_tool_is_a_lead_tool_with_a_task_id_and_nothing_else():
    assert "retry_review" in LEAD_TOOLS
    assert "moshpit_retry_review" in tool_names(True, "lead")
    for role in ("analyst", "architect", "designer", "planner", "reviewer", "backend-dev", "devops", None):
        assert "moshpit_retry_review" not in tool_names(False, role)
    by_name = {t.name: t for t in build_tools(_Rec(), True, "lead")}
    schema = by_name["moshpit_retry_review"].input_schema
    props = schema["properties"] if "properties" in schema else schema
    assert set(props) == {"task_id"}


def test_the_lead_tool_calls_the_run_tool_with_the_task_id():
    import asyncio
    rec = _Rec()
    by_name = {t.name: t for t in build_tools(rec, True, "lead")}
    asyncio.run(by_name["moshpit_retry_review"].handler({"task_id": "T-1"}))
    assert rec.calls == [("retry_review", "T-1")]


class _Rec:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def call(*args):
            self.calls.append((name, *args))
            return "ok"
        return call


def test_a_worker_run_that_calls_the_tool_anyway_is_refused(f, stepless):
    out = []

    async def dev(client, text, tools):
        if text.startswith("Task"):
            try:
                await tools.retry_review("T-1")
            except Exception as e:  # noqa: BLE001 - the test records what kind of refusal it was
                out.append(type(e).__name__)

    f.script.on["backend-dev"] = dev
    tid = _first_task(f)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: out, "the tool was called")
    assert out == ["PermissionError"] and not stepless and _count(f, "review retried") == 0


def test_a_lead_run_retries_through_its_tool(f, monkeypatch):
    """End to end: the first step fails, the lead is told, and its tool sends the task through the step again."""
    seen = []

    async def lead(client, text, tools):
        m = re.search(r"Task (\S+) is stuck: its review step failed", text)
        if m:
            seen.append(await tools.retry_review(m.group(1)))

    f.script.on["lead"] = lead
    svc = _svc(f)
    real, calls = svc._check_and_review, []

    async def flaky(pid, tid):
        calls.append(tid)
        if len(calls) == 1:
            raise RuntimeError("disk on fire")
        return await real(pid, tid)

    monkeypatch.setattr(svc, "_check_and_review", flaky)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = _first_task(f)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: seen, "the lead used the tool")
    f.until(lambda: len(calls) == 2, "the step ran again")
    assert tid in seen[0] or "review" in seen[0].lower()
    assert _count(f, "review retried", tid) == 1
    row = f.sql("SELECT actor_type FROM audit_event WHERE action = 'review retried' AND object_id = ?", tid)[0]
    assert row["actor_type"] == "agent"
