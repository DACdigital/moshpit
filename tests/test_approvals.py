import asyncio
import contextlib
import json

import pytest

from moshpit.flow import discovery
from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals, phases
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests import task_helpers as tasks
from tests.waiting import WAIT_S, until_async

LEAD = "A-01"  # template: the lead agent
DEV = "A-05"


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


@pytest.fixture
def bus():
    return EventBus()


def set_rules(conn, pid, *rules, autonomy="supervised", default="human", cap=None):
    """rules: (gate, mode, role_id, pattern)"""
    conn.execute("DELETE FROM gate_rule WHERE project_id = ?", (pid,))
    for gate, mode, role, pattern in rules:
        conn.execute(
            "INSERT INTO gate_rule (project_id, uid, gate, role_id, action_pattern, mode, level, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)", (pid, db.new_uid(), gate, role, pattern, mode, 4, db.now()))
    conn.execute("UPDATE project SET autonomy=?, default_gate_mode=?, budget_cap=? WHERE id=?",
                 (autonomy, default, json.dumps(cap) if cap else None, pid))
    conn.commit()


def audit_actions(conn):
    return [r["action"] for r in conn.execute("SELECT action FROM audit_event ORDER BY id")]


def raise_(conn, bus, pid, gate="spec", **kw):
    return approvals.raise_gate(conn, bus, pid, gate, kw.pop("title", "t"), **kw)


def agent_role(conn, pid, agent_id):
    return conn.execute("SELECT role_id FROM agent WHERE project_id=? AND id=?", (pid, agent_id)).fetchone()[0]


def test_raise_human_gate_opens_approval(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    res = raise_(conn, bus, pid, task_id=None, agent_id=DEV, payload={"x": 1})
    a = res.approval
    assert res.outcome == "pending" and a["id"] == "AP-1" and a["status"] == "open"
    assert a["mode"] == "human" and a["configured_mode"] == "human" and a["payload"] == {"x": 1}
    assert audit_actions(conn)[-1] == "raised approval"


def test_role_is_taken_from_agent(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None), ("spec", "auto", "backend-dev", None))
    assert agent_role(conn, pid, DEV) == "backend-dev"
    res = raise_(conn, bus, pid, agent_id=DEV)
    assert res.outcome == "approved" and res.approval["decider_kind"] == "auto"
    assert res.approval["decided_by"] == "moshpit"


def test_deny_creates_no_approval_only_audit(conn, bus, pid):
    set_rules(conn, pid, ("risky", "deny", None, "Bash(rm -rf*)"), ("risky", "human", None, None))
    res = raise_(conn, bus, pid, "risky", agent_id=DEV, action="Bash(rm -rf /)")
    assert res.outcome == "denied" and res.approval is None
    assert conn.execute("SELECT COUNT(*) FROM approval").fetchone()[0] == 0
    assert audit_actions(conn)[-1] == "denied gate request"


def test_reviewer_configured_but_human_effective(conn, bus, pid):
    set_rules(conn, pid, ("merge", "reviewer", None, None))
    a = raise_(conn, bus, pid, "merge").approval
    assert a["configured_mode"] == "reviewer" and a["mode"] == "human"


def test_autonomy_records_both_modes(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None), autonomy="autonomous")
    a = raise_(conn, bus, pid, agent_id=DEV).approval
    assert a["configured_mode"] == "human" and a["mode"] == "lead"


def test_lead_own_request_supervised_goes_to_human_autonomous_refused(conn, bus, pid):
    set_rules(conn, pid, ("risky", "lead", None, None))
    a = raise_(conn, bus, pid, "risky", agent_id=LEAD, action="Bash(x)").approval
    assert a["mode"] == "human" and a["configured_mode"] == "lead"
    set_rules(conn, pid, ("risky", "lead", None, None), autonomy="autonomous")
    res = raise_(conn, bus, pid, "risky", agent_id=LEAD, action="Bash(x)")
    assert res.outcome == "denied" and res.decision.refused


def test_human_approves_and_rejects(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    a1 = raise_(conn, bus, pid).approval["id"]
    a2 = raise_(conn, bus, pid).approval["id"]
    r1 = approvals.decide(conn, bus, pid, a1, "approve", decider_kind="human", decider_id="alex")
    r2 = approvals.decide(conn, bus, pid, a2, "reject", decider_kind="human", decider_id="alex", note="no")
    assert (r1["status"], r1["decider_kind"], r1["decided_by"]) == ("approved", "human", "alex")
    assert r2["status"] == "rejected" and r2["decision_note"] == "no" and r2["decided_at"]
    assert audit_actions(conn)[-2:] == ["approved approval", "rejected approval"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, a1, "reject", decider_kind="human", decider_id="alex")
    assert e.value.code == "APPROVAL_NOT_OPEN"


def test_answer_only_for_stuck_gate(conn, bus, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), ("spec", "human", None, None))
    q = raise_(conn, bus, pid, "stuck", payload={"question": "which db?"}).approval["id"]
    out = approvals.decide(conn, bus, pid, q, "answer", decider_kind="human", decider_id="alex",
                           answer={"text": "sqlite"})
    assert out["status"] == "answered" and out["answer"] == {"text": "sqlite"}
    s = raise_(conn, bus, pid, "spec").approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, s, "answer", decider_kind="human", decider_id="m", answer={"a": 1})
    assert e.value.code == "NOT_A_QUESTION"


def test_lead_decides_with_reason(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD)
    assert e.value.code == "NOTE_REQUIRED"
    out = approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="fine")
    assert out["status"] == "approved" and out["decider_kind"] == "lead"
    actor = conn.execute("SELECT actor_type, actor_id FROM audit_event ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(actor) == ("agent", LEAD)


def test_lead_cannot_decide_human_mode_or_non_lead_agent(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="x")
    assert e.value.code == "NOT_LEAD_MODE"
    set_rules(conn, pid, ("spec", "lead", None, None))
    b = raise_(conn, bus, pid, agent_id=LEAD).approval["id"]  # mode human by guard
    with pytest.raises(GateError):
        approvals.decide(conn, bus, pid, b, "approve", decider_kind="lead", decider_id=LEAD, note="x")
    c = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, c, "approve", decider_kind="lead", decider_id=DEV, note="x")
    assert e.value.code == "NOT_LEAD"


def test_lead_self_approval_blocked_even_if_mode_flipped(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    conn.execute("UPDATE approval SET agent_id = ? WHERE id = ?", (LEAD, a))  # request by the lead
    conn.commit()
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="x")
    assert e.value.code == "SELF_APPROVAL"


def test_budget_cap_blocks_lead_decision(conn, bus, pid):
    set_rules(conn, pid, ("budget", "lead", None, None), cap={"usd_per_task": 20})
    ok = raise_(conn, bus, pid, "budget", agent_id=DEV, payload={"requested": {"usd_per_task": 15}}).approval
    assert ok["mode"] == "lead"
    big = raise_(conn, bus, pid, "budget", agent_id=DEV, payload={"requested": {"usd_per_task": 50}}).approval
    assert big["mode"] == "human"  # above the cap, supervised
    conn.execute("UPDATE approval SET mode='lead' WHERE id=?", (big["id"],))
    conn.commit()
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, big["id"], "approve", decider_kind="lead", decider_id=LEAD, note="x")
    assert e.value.code == "OVER_CAP"


def test_reverse_lead_decision_by_human(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="ok")
    out = approvals.reverse(conn, bus, pid, a, decider_id="alex", note="wrong call")
    assert out["status"] == "reversed" and out["decider_kind"] == "lead"
    last = conn.execute("SELECT detail FROM audit_event WHERE action='reversed approval'").fetchone()
    d = json.loads(last[0])
    assert d["previous_status"] == "approved" and d["note"] == "wrong call"


def test_reverse_rules(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None), ("merge", "auto", None, None))
    h = raise_(conn, bus, pid).approval["id"]
    with pytest.raises(GateError) as e:  # still open
        approvals.reverse(conn, bus, pid, h, decider_id="m")
    assert e.value.code == "NOT_REVERSIBLE"
    approvals.decide(conn, bus, pid, h, "approve", decider_kind="human", decider_id="m")
    with pytest.raises(GateError) as e:  # a human decision is final
        approvals.reverse(conn, bus, pid, h, decider_id="m")
    assert e.value.code == "NOT_REVERSIBLE"
    auto = raise_(conn, bus, pid, "merge").approval["id"]
    assert approvals.reverse(conn, bus, pid, auto, decider_id="m")["status"] == "reversed"


def test_take_over(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    out = approvals.take_over(conn, bus, pid, a, decider_id="alex")
    assert out["mode"] == "human" and out["status"] == "open" and out["configured_mode"] == "lead"
    with pytest.raises(GateError):
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="x")
    assert approvals.decide(conn, bus, pid, a, "approve", decider_kind="human", decider_id="m")["status"] == "approved"
    with pytest.raises(GateError) as e:
        approvals.take_over(conn, bus, pid, a, decider_id="m")
    assert e.value.code == "APPROVAL_NOT_OPEN"


def test_escalate_supervised(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    out = approvals.escalate(conn, bus, pid, a, decider_id=LEAD, note="needs a human, I recommend yes")
    assert out["escalated"] == 1 and out["mode"] == "human" and out["status"] == "open"
    assert out["decision_note"].startswith("needs a human")
    assert audit_actions(conn)[-1] == "escalated approval"


def test_escalate_autonomous_parks_task(conn, bus, pid):
    set_rules(conn, pid, ("stuck", "lead", None, None), autonomy="autonomous")
    t = tasks.create_task(conn, pid, "t", actor_id="m")
    for to in ("spec", "ready", "building"):
        tasks.transition(conn, bus, pid, t, to, actor_id="m", via_gate=True)
    a = raise_(conn, bus, pid, "stuck", agent_id=DEV, task_id=t).approval["id"]
    approvals.escalate(conn, bus, pid, a, decider_id=LEAD, note="cannot decide")
    row = conn.execute("SELECT status, status_before_stuck FROM task WHERE id=?", (t,)).fetchone()
    assert tuple(row) == ("stuck", "building")
    assert "parked task" in audit_actions(conn)


def test_events_published(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))

    async def run():
        q = bus.subscribe()
        a = raise_(conn, bus, pid).approval["id"]
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="human", decider_id="m")
        await until_async(lambda: q.qsize() >= 2, what="the created and decided events")
        return [q.get_nowait() for _ in range(q.qsize())]

    evs = asyncio.run(run())
    assert [e["event"] for e in evs] == ["created", "decided"]
    assert evs[0]["kind"] == "approval" and evs[1]["status"] == "approved" and evs[1]["project_id"] == pid


def test_wait_for_decision(conn, bus, pid, tmp_path):
    set_rules(conn, pid, ("spec", "human", None, None))
    a = raise_(conn, bus, pid).approval["id"]
    path = conn.execute("PRAGMA database_list").fetchone()["file"]

    async def run():
        # the usual wait (tests/waiting.py)
        waiter = asyncio.create_task(approvals.wait_for_decision(bus, lambda: db.connect(path), pid, a, timeout=WAIT_S))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        approvals.decide(conn, bus, pid, a, "reject", decider_kind="human", decider_id="m", note="no")
        return await waiter

    out = asyncio.run(run())
    assert out["status"] == "rejected"

    async def already():  # already decided: returns at once
        # the usual wait (tests/waiting.py)
        return await approvals.wait_for_decision(bus, lambda: db.connect(path), pid, a, timeout=WAIT_S)

    assert asyncio.run(already())["status"] == "rejected"


def test_wait_for_decision_timeout(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    a = raise_(conn, bus, pid).approval["id"]
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(approvals.wait_for_decision(bus, lambda: db.connect(path), pid, a, timeout=0.05))


def test_expiry(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    a = raise_(conn, bus, pid, expires_at="2000-01-01T00:00:00+00:00").approval["id"]
    assert approvals.expire_due(conn, bus, pid) == [a]
    assert approvals.get(conn, pid, a)["status"] == "expired"
    with pytest.raises(GateError):
        approvals.decide(conn, bus, pid, a, "approve", decider_kind="human", decider_id="m")


# ---- task transitions ----

def mk_task(conn, pid):
    return tasks.create_task(conn, pid, "task", actor_id="m")


def test_task_happy_path_with_gates(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None), ("merge", "human", None, None))
    t = mk_task(conn, pid)
    tasks.transition(conn, bus, pid, t, "spec", actor_id="m")
    with pytest.raises(GateError) as e:
        tasks.transition(conn, bus, pid, t, "ready", actor_id="m")
    assert e.value.code == "GATE_REQUIRED"
    a = raise_(conn, bus, pid, "spec", task_id=t).approval["id"]
    approvals.decide(conn, bus, pid, a, "approve", decider_kind="human", decider_id="m")
    assert tasks.get(conn, pid, t)["status"] == "ready"  # spec approval moves the task
    for to in ("building", "review"):
        tasks.transition(conn, bus, pid, t, to, actor_id="m")
    with pytest.raises(GateError) as e:
        tasks.transition(conn, bus, pid, t, "done", actor_id="m")
    assert e.value.code == "GATE_REQUIRED"
    m = raise_(conn, bus, pid, "merge", task_id=t).approval["id"]
    approvals.decide(conn, bus, pid, m, "approve", decider_kind="human", decider_id="m")
    assert tasks.transition(conn, bus, pid, t, "done", actor_id="m")["status"] == "done"
    assert "changed task status" in audit_actions(conn)


def test_invalid_transitions(conn, bus, pid):
    t = mk_task(conn, pid)
    for bad in ("ready", "building", "review", "done", "stuck", "backlog"):
        with pytest.raises(GateError) as e:
            tasks.transition(conn, bus, pid, t, bad, actor_id="m")
        assert e.value.code == "BAD_TRANSITION"
    with pytest.raises(GateError) as e:
        tasks.transition(conn, bus, pid, t, "nonsense", actor_id="m")
    assert e.value.code == "UNKNOWN_STATUS"


def test_stuck_and_resume_reassign(conn, bus, pid):
    t = mk_task(conn, pid)
    for to in ("spec", "ready", "building"):
        tasks.transition(conn, bus, pid, t, to, actor_id="m", via_gate=True)
    conn.execute("UPDATE task SET agent_id = ? WHERE id = ?", (DEV, t))
    conn.commit()
    s = tasks.transition(conn, bus, pid, t, "stuck", actor_id="m")
    assert s["status"] == "stuck" and s["status_before_stuck"] == "building"
    assert tasks.transition(conn, bus, pid, t, "building", actor_id="m")["status_before_stuck"] is None
    tasks.transition(conn, bus, pid, t, "stuck", actor_id="m")
    r = tasks.transition(conn, bus, pid, t, "ready", actor_id="m")
    assert r["status"] == "ready" and r["agent_id"] is None


def test_review_back_to_building_and_cancel(conn, bus, pid):
    t = mk_task(conn, pid)
    for to in ("spec", "ready", "building", "review", "building"):
        tasks.transition(conn, bus, pid, t, to, actor_id="m", via_gate=True)
    assert tasks.transition(conn, bus, pid, t, "cancelled", actor_id="m")["status"] == "cancelled"
    for to in ("building", "backlog", "cancelled"):  # final
        with pytest.raises(GateError):
            tasks.transition(conn, bus, pid, t, to, actor_id="m")
    d = mk_task(conn, pid)
    for to in ("spec", "ready", "building", "review"):
        tasks.transition(conn, bus, pid, d, to, actor_id="m", via_gate=True)
    tasks.transition(conn, bus, pid, d, "done", actor_id="m", via_gate=True)
    with pytest.raises(GateError):  # done cannot be cancelled
        tasks.transition(conn, bus, pid, d, "cancelled", actor_id="m")


def test_task_not_found(conn, bus, pid):
    with pytest.raises(GateError) as e:
        tasks.transition(conn, bus, pid, "T-99", "spec", actor_id="m")
    assert e.value.code == "TASK_NOT_FOUND"


def test_reverse_spec_approval_returns_task_to_spec(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    t = mk_task(conn, pid)
    tasks.transition(conn, bus, pid, t, "spec", actor_id="m")
    a = raise_(conn, bus, pid, "spec", agent_id=DEV, task_id=t).approval["id"]
    approvals.decide(conn, bus, pid, a, "approve", decider_kind="lead", decider_id=LEAD, note="ok")
    assert tasks.get(conn, pid, t)["status"] == "ready"
    approvals.reverse(conn, bus, pid, a, decider_id="m")
    assert tasks.get(conn, pid, t)["status"] == "spec"


# ---- phase exit ----

def phase_status(conn, pid):
    return {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM phase WHERE project_id=?", (pid,))}


def read_documents(conn, pid):
    """The fingerprint a signer of the Discovery gate sends: here of what the project holds."""
    return discovery.fingerprint(conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()[0])


def test_phase_exit_on_approval(conn, bus, pid):
    set_rules(conn, pid, ("phase", "human", None, None))
    res = raise_(conn, bus, pid, "phase", title="Approve the brief")
    a = res.approval
    assert a["payload"]["phase_id"] == "discovery"
    assert phase_status(conn, pid) == {"discovery": "at_gate", "design": "pending", "build": "pending"}
    row = conn.execute("SELECT exit_approval_id FROM phase WHERE id='discovery'").fetchone()
    assert row[0] == a["id"]
    approvals.decide(conn, bus, pid, a["id"], "approve", decider_kind="human", decider_id="m",
                     seen=read_documents(conn, pid))
    assert phase_status(conn, pid) == {"discovery": "done", "design": "active", "build": "pending"}
    p = conn.execute("SELECT current_phase FROM project WHERE id=?", (pid,)).fetchone()
    assert p[0] == "design"
    row = conn.execute("SELECT ended_at FROM phase WHERE id='discovery'").fetchone()
    assert row[0]
    assert conn.execute("SELECT started_at FROM phase WHERE id='design'").fetchone()[0]
    assert "advanced phase" in audit_actions(conn)


def test_phase_reject_returns_to_active(conn, bus, pid):
    set_rules(conn, pid, ("phase", "human", None, None))
    a = raise_(conn, bus, pid, "phase").approval["id"]
    approvals.decide(conn, bus, pid, a, "reject", decider_kind="human", decider_id="m", note="more")
    assert phase_status(conn, pid)["discovery"] == "active"
    # can be raised again
    assert raise_(conn, bus, pid, "phase").approval["id"] == "AP-2"


def test_phase_auto_approved_exits_at_once(conn, bus, pid):
    set_rules(conn, pid, ("phase", "auto", None, None))
    raise_(conn, bus, pid, "phase")
    assert phase_status(conn, pid)["design"] == "active"


def test_phase_lead_decides_in_autonomous(conn, bus, pid):
    set_rules(conn, pid, ("phase", "human", None, None), autonomy="autonomous")
    a = raise_(conn, bus, pid, "phase", agent_id=agent_for_role(conn, pid, "analyst")).approval
    assert a["mode"] == "lead"
    approvals.decide(conn, bus, pid, a["id"], "approve", decider_kind="lead", decider_id=LEAD, note="brief ok",
                     seen=read_documents(conn, pid))
    assert phase_status(conn, pid)["design"] == "active"


def agent_for_role(conn, pid, role):
    return conn.execute("SELECT id FROM agent WHERE project_id=? AND role_id=?", (pid, role)).fetchone()[0]


def test_phase_gate_rules(conn, bus, pid):
    set_rules(conn, pid, ("phase", "human", None, None))
    with pytest.raises(GateError) as e:
        raise_(conn, bus, pid, "phase", payload={"phase_id": "design"})  # not active
    assert e.value.code == "PHASE_NOT_ACTIVE"
    with pytest.raises(GateError) as e:
        raise_(conn, bus, pid, "phase", payload={"phase_id": "nope"})
    assert e.value.code == "UNKNOWN_PHASE"
    conn.execute("UPDATE phase SET exit_gate='none' WHERE id='discovery'")
    conn.commit()
    with pytest.raises(GateError) as e:
        raise_(conn, bus, pid, "phase")
    assert e.value.code == "PHASE_NO_GATE"


def test_phase_reversal_reopens(conn, bus, pid):
    set_rules(conn, pid, ("phase", "auto", None, None))
    a = raise_(conn, bus, pid, "phase").approval["id"]
    approvals.reverse(conn, bus, pid, a, decider_id="m", note="too early")
    assert phase_status(conn, pid) == {"discovery": "reopened", "design": "pending", "build": "pending"}
    assert conn.execute("SELECT current_phase FROM project").fetchone()[0] == "discovery"


def test_last_phase_gate_just_finishes(conn, bus, pid):
    set_rules(conn, pid, ("phase", "auto", None, None))
    conn.execute("UPDATE phase SET exit_gate='phase' WHERE id='build'")
    for ph in ("discovery", "design"):
        raise_(conn, bus, pid, "phase", payload={"phase_id": ph})
    raise_(conn, bus, pid, "phase", payload={"phase_id": "build"})
    assert phase_status(conn, pid)["build"] == "done"
    assert conn.execute("SELECT current_phase FROM project").fetchone()[0] == "build"
    assert phases  # module imported


# ---- withdraw ----

def _changed_gate(conn, bus, pid, repo, *, now="new text\n"):
    """An item with an approved spec, then a changed spec gate that holds a task."""
    from moshpit.flow.gitio import commit_paths
    rel = ".moshpit/specs/R-1.md"
    (repo / ".moshpit" / "specs").mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("old text\n")
    commit_paths(repo, [rel], "spec")
    old_commit = approvals._head(str(repo))
    t = mk_task(conn, pid)
    tasks.transition(conn, bus, pid, t, "spec", actor_id="m")
    conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES (?, 'R-1', ?, 'draft')", (pid, now))
    (repo / rel).write_text(now)
    payload = {"item_id": "R-1", "changed": True, "held_tasks": [t], "changed_body": now,
               "previous": {"body": "old text\n", "approved_commit": old_commit}}
    gate = raise_(conn, bus, pid, "spec", task_id=t, payload=payload).approval["id"]
    return gate, t, old_commit, repo / rel


def _spec(conn, pid):
    return conn.execute("SELECT body, status, approved_commit FROM spec WHERE item_id = 'R-1'").fetchone()


def test_withdraw_restores_the_last_approved_spec(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    gate, t, old_commit, path = _changed_gate(conn, bus, pid, repo)
    approvals.decide(conn, bus, pid, gate, "withdraw", decider_kind="human", decider_id="m", note="mistake")
    s = _spec(conn, pid)
    assert (s["body"], s["status"], s["approved_commit"]) == ("old text\n", "approved", old_commit)
    assert path.read_text() == "old text\n"
    assert tasks.get(conn, pid, t)["status"] == "ready"


def test_withdraw_leaves_a_newer_draft_to_its_own_gate(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    gate, t, _, path = _changed_gate(conn, bus, pid, repo)
    conn.execute("UPDATE spec SET body = 'newer text\n' WHERE item_id = 'R-1'")  # the item changed again
    path.write_text("newer text\n")
    approvals.decide(conn, bus, pid, gate, "withdraw", decider_kind="human", decider_id="m")
    s = _spec(conn, pid)
    assert (s["body"], s["status"]) == ("newer text\n", "draft")
    assert path.read_text() == "newer text\n"
    assert tasks.get(conn, pid, t)["status"] == "spec"  # still held by the newer gate


def test_withdrawn_phase_gate_puts_the_phase_back_to_active(conn, bus, pid):
    set_rules(conn, pid, ("phase", "human", None, None))
    a = raise_(conn, bus, pid, "phase", title="Approve the brief").approval["id"]
    assert phase_status(conn, pid)["discovery"] == "at_gate"
    approvals.decide(conn, bus, pid, a, "withdraw", decider_kind="human", decider_id="m")
    assert phase_status(conn, pid)["discovery"] == "active"


def test_lead_cannot_withdraw(conn, bus, pid):
    set_rules(conn, pid, ("spec", "lead", None, None))
    a = raise_(conn, bus, pid, "spec", agent_id=DEV).approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, a, "withdraw", decider_kind="lead", decider_id=LEAD, note="x")
    assert e.value.status == 403 and e.value.code == "LEAD_CANNOT_WITHDRAW"


def _plan_with(spec):
    from tests.flow_env import PLAN
    item = PLAN["milestones"][0]["items"][0]
    return {"milestones": [{"id": "M1", "name": "Core", "items": [dict(item, spec=spec)]}]}


def _replan(conn, bus, pid, repo, spec):
    from moshpit.flow import plan
    project = {"id": pid, "repo_path": str(repo)}
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (pid,))  # a plan is written only in Build
    conn.commit()
    return plan.write_plan(conn, bus, project, _plan_with(spec), agent_id=None, actor_id="planner")


def _open_gates(conn, pid):
    return [r["id"] for r in conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'open' ORDER BY rowid", (pid,))]


def test_chain_of_changed_gates_withdraw_newest_then_oldest(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    _replan(conn, bus, pid, repo, "1. text one.")
    g0 = _open_gates(conn, pid)[0]
    approvals.decide(conn, bus, pid, g0, "approve", decider_kind="human", decider_id="m")
    approved = _spec(conn, pid)
    t = conn.execute("SELECT id FROM task WHERE project_id = ?", (pid,)).fetchone()["id"]
    assert tasks.get(conn, pid, t)["status"] == "ready"
    _replan(conn, bus, pid, repo, "1. text two.")
    _replan(conn, bus, pid, repo, "1. text three.")
    g1, g2 = _open_gates(conn, pid)
    assert tasks.get(conn, pid, t)["status"] == "spec"
    approvals.decide(conn, bus, pid, g2, "withdraw", decider_kind="human", decider_id="m")
    s = _spec(conn, pid)
    assert (s["body"], s["status"]) == (approved["body"], "approved")
    assert tasks.get(conn, pid, t)["status"] == "ready"
    approvals.decide(conn, bus, pid, g1, "withdraw", decider_kind="human", decider_id="m")
    s = _spec(conn, pid)
    assert (s["body"], s["status"], s["approved_commit"]) == (approved["body"], "approved", approved["approved_commit"])
    assert (repo / ".moshpit" / "specs" / "R-1.md").read_text() == approved["body"]
    assert tasks.get(conn, pid, t)["status"] == "ready"


def test_chain_of_changed_gates_withdraw_oldest_then_newest(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    _replan(conn, bus, pid, repo, "1. text one.")
    approvals.decide(conn, bus, pid, _open_gates(conn, pid)[0], "approve", decider_kind="human", decider_id="m")
    approved = _spec(conn, pid)
    t = conn.execute("SELECT id FROM task WHERE project_id = ?", (pid,)).fetchone()["id"]
    _replan(conn, bus, pid, repo, "1. text two.")
    _replan(conn, bus, pid, repo, "1. text three.")
    g1, g2 = _open_gates(conn, pid)
    approvals.decide(conn, bus, pid, g1, "withdraw", decider_kind="human", decider_id="m")
    assert _spec(conn, pid)["body"] == "1. text three.\n" and tasks.get(conn, pid, t)["status"] == "spec"  # g2 owns it
    approvals.decide(conn, bus, pid, g2, "withdraw", decider_kind="human", decider_id="m")
    s = _spec(conn, pid)
    assert (s["body"], s["status"]) == (approved["body"], "approved")
    assert tasks.get(conn, pid, t)["status"] == "ready"


def _refused(conn, bus, pid, gate):
    before = (_spec(conn, pid), conn.execute("SELECT id, status FROM task").fetchall() and
              [tuple(r) for r in conn.execute("SELECT id, status FROM task ORDER BY id")])
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, gate, "withdraw", decider_kind="human", decider_id="m", note="x")
    assert e.value.status == 409 and e.value.code == "WITHDRAW_NOT_SAFE"
    assert approvals.get(conn, pid, gate)["status"] == "open"
    after = (_spec(conn, pid), [tuple(r) for r in conn.execute("SELECT id, status FROM task ORDER BY id")])
    assert tuple(before[0]) == tuple(after[0]) and before[1] == after[1]


def test_withdraw_refused_for_a_new_spec_gate(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    _replan(conn, bus, pid, repo, "1. text one.")
    gate = _open_gates(conn, pid)[0]
    conn.execute("INSERT OR REPLACE INTO spec (project_id, item_id, body, status) VALUES (?, 'R-1', 'text one', 'draft')",
                 (pid,))
    _refused(conn, bus, pid, gate)


def test_withdraw_refused_for_a_changed_gate_without_approved_text(conn, bus, pid, repo):
    set_rules(conn, pid, ("spec", "human", None, None))
    _replan(conn, bus, pid, repo, "1. text one.")  # never approved
    _replan(conn, bus, pid, repo, "1. text two.")
    gate = _open_gates(conn, pid)[-1]
    assert approvals.get(conn, pid, gate)["payload"].get("changed")
    _refused(conn, bus, pid, gate)


def test_withdraw_refused_for_a_scenarios_gate(conn, bus, pid):
    set_rules(conn, pid, ("spec", "human", None, None))
    gate = raise_(conn, bus, pid, "spec", payload={"kind": "scenarios", "item_id": "R-1"}).approval["id"]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, pid, gate, "withdraw", decider_kind="human", decider_id="m")
    assert e.value.status == 409 and e.value.code == "WITHDRAW_NOT_SAFE" and "waive" in e.value.message
    assert approvals.get(conn, pid, gate)["status"] == "open"


# a write that comes too late -------------------------------------------------------------

def just_before_the_write(conn, other):
    """Run `other(second connection)` once, after the next call on `conn` has read and before it writes."""
    ran = []

    def on_statement(sql):
        if sql.startswith("BEGIN") and not ran:
            ran.append(sql)
            with contextlib.closing(db.connect(conn.execute("PRAGMA database_list").fetchone()["file"])) as c:
                other(c)
                c.commit()
    conn.set_trace_callback(on_statement)
    return ran


def by_human(outcome):
    return lambda c, a: approvals.decide(c, EventBus(), "demo", a, outcome, decider_kind="human", decider_id="po", note="mine")


def by_lead(outcome):
    return lambda c, a: approvals.decide(c, EventBus(), "demo", a, outcome, decider_kind="lead", decider_id=LEAD, note="late")


def take(c, a):
    return approvals.take_over(c, EventBus(), "demo", a, decider_id="po")


def undo(c, a):
    return approvals.reverse(c, EventBus(), "demo", a, decider_id="po")


def approve_in_time(c, a):
    c.execute("UPDATE approval SET expires_at = NULL WHERE id = ?", (a,))
    by_human("approve")(c, a)


@pytest.mark.parametrize("first, late", [
    (take, by_lead("approve")), (take, by_lead("reject")),
    (by_human("approve"), by_lead("reject")),
    (by_human("approve"), lambda c, a: approvals.escalate(c, EventBus(), "demo", a, decider_id=LEAD, note="late")),
    (take, lambda c, a: approvals.escalate(c, EventBus(), "demo", a, decider_id=LEAD, note="late")),
    (by_lead("approve"), take), (take, take),
    (undo, undo),
    (approve_in_time, lambda c, a: approvals.expire_due(c, EventBus(), "demo")),
], ids=["take over, lead approves", "take over, lead rejects", "decided, lead rejects", "decided, lead escalates",
        "take over, lead escalates", "lead decided, take over", "taken over twice", "reversed twice", "decided, expires"])
def test_a_write_that_comes_too_late_changes_nothing(conn, bus, pid, first, late):
    set_rules(conn, pid, ("spec", "lead", None, None))
    aid = raise_(conn, bus, pid, agent_id=DEV).approval["id"]
    if first is undo:
        by_lead("approve")(conn, aid)
    if first is approve_in_time:
        conn.execute("UPDATE approval SET expires_at = '2020-01-01T00:00:00Z' WHERE id = ?", (aid,))
        conn.commit()
    after_first = []

    def other(c):
        first(c, aid)
        after_first.extend([approvals.get(c, pid, aid), audit_actions(c)])
    ran = just_before_the_write(conn, other)
    if first is approve_in_time:
        assert late(conn, aid) == []
    else:
        with pytest.raises(GateError) as e:
            late(conn, aid)
        assert e.value.status == 409
    assert ran and after_first
    assert [approvals.get(conn, pid, aid), audit_actions(conn)] == after_first
