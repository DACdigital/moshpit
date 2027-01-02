"""Approvals: raise at a gate, decide, reverse, take over, escalate, expire, wait.

Every change writes an audit event in the same transaction and publishes an `approval` event on
the bus (after commit), so the UI and waiting workers can react.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import Any, Callable

from moshpit.flow import merge_hold
from moshpit import audit, db, gitsafe, prompt_edit, role_edit, stops
from moshpit.flow import autopilot
from moshpit.digest import cut_words
from moshpit.gates import phases, tasks
from moshpit.gates.engine import Decision, decide_mode, load_policy
from moshpit.gates.errors import GateError
from moshpit.gates.proposals import SAID_OUTSIDE, why_for_the_human
from moshpit.gates.routing import (classify, is_crew_question, known_kind, settle_prompt, settle_proposal,
                                    settle_question)
from moshpit.gitsafe import host_env, no_programs
from moshpit.safe_read import write_bytes_under

log = logging.getLogger(__name__)

GATES = ("phase", "spec", "risky", "merge", "budget", "stuck", "role", "question", "proposal", "dependency", "scenario_change")
ANSWERABLE = ("stuck", "question")
UNPARKED_VIA = "answered"  # on the transition that takes a parked task back
OUTCOMES = {"approve": "approved", "reject": "rejected", "answer": "answered", "withdraw": "withdrawn", "hold": "withdrawn"}


@dataclass
class GateResult:
    outcome: str  # pending (waits for a decision), approved (automatic) or denied (no approval)
    approval: dict | None
    decision: Decision


def _approval(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["payload"] = json.loads(d["payload"])
    d["answer"] = json.loads(d["answer"]) if d["answer"] else None
    d["draft_answer"] = json.loads(d["draft_answer"]) if d.get("draft_answer") else None
    return d


STEP_FAILED = "decision step failed"  # the audit action of a step after a decision that failed and was cleaned up


MERGE_STEP = "merge"  # the step of an approved merge that was refused or failed
# The refusals a person can clear without a new commit, so that the same approval can still merge.
# While one of these holds, moshpit runs no git in the project, so no commit can be read.
UNREAD_CODES = ("GIT_CONDITIONAL_INCLUDE", "GIT_CONFIG_REFUSED", "GIT_COMMONDIR")
MERGE_RETRY_CODES = ("MERGE_BLOCKED", "REPO_DIRTY", "WRONG_BRANCH", "MERGE_CHECK_ERROR", "MERGE_SCAN_FAILED",
                     "CHECKS_REQUIRED", "GIT_FAILED", "TAKEOVER_REFUSED",
                     *UNREAD_CODES)


@dataclass
class StepFailures:
    warning: str
    merge_retry: bool  # the approved merge did not happen, and asking for it again can work


def branch_commit(repo: str, branch: str | None) -> str | None:
    """The commit a task branch is at, None when git cannot say: the branch is gone, or a `.git/commondir` file makes
    git read the branches of another folder."""
    if os.path.lexists(os.path.join(repo, ".git", "commondir")):
        return None
    try:
        return gitsafe.branch_sha(repo, branch or "")
    except (GateError, OSError, ValueError, subprocess.SubprocessError):
        return None


def step_failures(conn: sqlite3.Connection, project_id: str, approval_id: str | None = None,
                  superseded: frozenset[str] = frozenset()) -> dict[str, StepFailures]:
    """Approval id -> what failed after the decision: its note, cover or exception entry (or accepted design file) was
    not saved, or its merge did not happen. A merge counts until the task is done or its branch has another commit. Derived from the failure audit
    rows, so it holds after a reload, in another tab and for another human. A reverse of the approval starts it over:
    the warning is gone until a step fails again. The text has no path. `superseded`: approvals whose kept reason for no
    merge no longer holds."""
    sql = "SELECT object_id, action, detail FROM audit_event WHERE project_id = ? AND object_type = 'approval' AND action IN (?, ?)"
    args: list = [project_id, STEP_FAILED, "reversed approval"]
    if approval_id:
        sql, args = sql + " AND object_id = ?", [*args, approval_id]
    steps: dict[str, dict[str, dict]] = {}
    for r in conn.execute(sql + " ORDER BY id", args):
        if r["action"] != STEP_FAILED:
            steps.pop(r["object_id"], None)
            continue
        d = json.loads(r["detail"] or "{}")
        if d.get("message"):
            steps.setdefault(r["object_id"], {})[d.get("step", "")] = d
    for aid in superseded & steps.keys():
        steps[aid].pop(MERGE_STEP, None)
    retry = set()
    for aid in [k for k, by_step in steps.items() if MERGE_STEP in by_step]:
        r = conn.execute("SELECT t.status, t.branch, p.repo_path, NOT EXISTS (SELECT 1 FROM approval b WHERE"
                         " b.project_id = a.project_id AND b.task_id = a.task_id AND b.gate = 'merge' AND"
                         " b.rowid > a.rowid) AS current FROM approval a JOIN task t ON t.project_id = a.project_id"
                         " AND t.id = a.task_id JOIN project p ON p.id = a.project_id"
                         " WHERE a.project_id = ? AND a.id = ?", (project_id, aid)).fetchone()
        if not r:
            continue
        why = steps[aid][MERGE_STEP]
        commit = None if r["status"] == "done" else branch_commit(r["repo_path"], r["branch"])
        # While git is not run in the repo, no commit can be read: that says nothing about the branch having moved.
        unread = why.get("code") in UNREAD_CODES and None in (commit, why.get("commit"))
        if r["status"] == "done" or (commit != why.get("commit") and not unread):
            del steps[aid][MERGE_STEP]
        elif (commit or unread) and why.get("code") in MERGE_RETRY_CODES and r["status"] == "review" and r["current"]:
            retry.add(aid)
    return {aid: StepFailures("; ".join(d["message"] for d in by_step.values()), aid in retry) for aid, by_step in steps.items() if by_step}


def _with_failures(a: dict, failures: dict[str, StepFailures]) -> dict:
    f = failures.get(a["id"])
    a["decision_warning"], a["merge_retry"] = (f.warning or None, f.merge_retry) if f else (None, False)
    return a


def _card_failures(conn: sqlite3.Connection, project_id: str, approval_id: str | None,
                   merge_on_github: bool) -> tuple[dict, dict[str, StepFailures]]:
    """What a reader of cards shows: (the gates that are merged on GitHub, what failed per approval). On such a gate
    "Retry merge" is offered when moshpit stopped, not while it waits."""
    merges = {}
    if merge_on_github:
        from moshpit.flow import github_wait  # it imports this package's modules

        merges = github_wait.cards(conn, project_id)
    failures = step_failures(conn, project_id, approval_id, frozenset(g for g, c in merges.items() if c.moving))
    for gate, card in merges.items():
        f = failures.get(gate)
        failures[gate] = StepFailures(f.warning if f else "", bool(card.wait and card.wait["try_again"]))
    return merges, failures


def _card(row: sqlite3.Row, merges: dict, failures: dict[str, StepFailures]) -> dict:
    a = _with_failures(_approval(row), failures)
    if a["id"] in merges:
        a["merge_wait"] = merges[a["id"]].wait
    return a


def list_approvals(conn: sqlite3.Connection, project_id: str, status: str | None = None,
                   inbox: bool | None = None, waiting: bool = False, *,
                   merge_on_github: bool = False) -> list[dict]:
    """Newest first. inbox=False leaves out PO questions and proposals, inbox=True gives only those. waiting=True gives
    only what waits for a person: the open ones and the approved merges to retry. `merge_on_github`: that way of merging
    is on, so what a gate on it offers comes from the merge step, and `merge_wait` says where it stands."""
    sql, args = "SELECT * FROM approval WHERE project_id = ?", [project_id]
    if status:
        sql, args = sql + " AND status = ?", [*args, status]
    if inbox is not None:
        sql += (" AND gate IN ('question','proposal')" if inbox else " AND gate NOT IN ('question','proposal')")
    merges, failures = _card_failures(conn, project_id, None, merge_on_github)
    if waiting:
        retry = [aid for aid, f in failures.items() if f.merge_retry]
        sql, args = sql + f" AND (status = 'open' OR id IN ({','.join('?' * len(retry))}))", [*args, *retry]
    return mark_gone(conn, project_id, [_card(r, merges, failures)
                                        for r in conn.execute(sql + " ORDER BY rowid DESC", args)])


def mark_gone(conn: sqlite3.Connection, project_id: str, items: list[dict]) -> list[dict]:
    """Set `asker_gone` on each open question whose asking runs have all ended: nobody waits for its answer. A
    question no run asked is left as it is."""
    for a in items:
        if a["status"] != "open" or a["gate"] not in ANSWERABLE:
            continue
        runs = [r for r in (a["run_id"], *(a["payload"] or {}).get("folded_runs", [])) if r]
        marks = ",".join("?" * len(runs))
        if runs and not conn.execute(f"SELECT 1 FROM run WHERE project_id = ? AND id IN ({marks}) AND ended_at IS NULL",
                                     (project_id, *runs)).fetchone():
            a["asker_gone"] = True
    return items


def waiting_for_person(conn: sqlite3.Connection, project_id: str, *, merge_on_github: bool = False) -> dict[str, int]:
    """What waits for a person, split as the screens list it: passes on Approvals; agent questions on Open questions
    together with PO inbox questions; PO inbox proposals."""
    out = dict.fromkeys(("approvals", "questions", "proposals"), 0)
    for a in list_approvals(conn, project_id, waiting=True, merge_on_github=merge_on_github):
        if a["merge_retry"]:  # approved, and Approvals still lists it under "Waiting for you"
            out["approvals"] += 1
        elif a["status"] == "open" and a["mode"] == "human":
            asked = a["gate"] == "stuck" and bool(a["payload"].get("question") or a["payload"].get("questions"))
            kind = "proposals" if a["gate"] == "proposal" else "questions" if asked or a["gate"] == "question" else "approvals"
            out[kind] += 1
    return out


def crew_answered(conn: sqlite3.Connection, project_id: str) -> int:
    """All time, how many crew questions (routing.is_crew_question) the lead answered or rejected. A human decision,
    an MCP decision, a decision a human later reversed and a stuck gate that asks nothing are not counted."""
    rows = conn.execute("SELECT gate, payload FROM approval WHERE project_id = ? AND decider_kind = 'lead'"
                        " AND status IN ('answered', 'rejected') AND gate IN ('stuck', 'question')", (project_id,))
    return sum(1 for r in rows if is_crew_question(r["gate"], json.loads(r["payload"] or "{}")))


def draft_answer(conn: sqlite3.Connection, project_id: str, approval_id: str, text: str, *, by: str) -> dict:
    """Store a suggested answer for the human to read. It never decides: the approval stays open."""
    a = get(conn, project_id, approval_id)
    if a["status"] != "open":
        raise GateError(409, "APPROVAL_NOT_OPEN", f"approval {approval_id} is {a['status']}, not open")
    _update(conn, project_id, approval_id,
            draft_answer=db.dumps({"text": text, "by": by, "at": db.now()}))
    return get(conn, project_id, approval_id)


def get(conn: sqlite3.Connection, project_id: str, approval_id: str, *, merge_on_github: bool = False) -> dict:
    row = conn.execute("SELECT * FROM approval WHERE project_id = ? AND id = ?",
                       (project_id, approval_id)).fetchone()
    if not row:
        raise GateError(404, "APPROVAL_NOT_FOUND", f"approval '{approval_id}' not found")
    return _card(row, *_card_failures(conn, project_id, approval_id, merge_on_github))


def _publish(bus, event: str, a: dict) -> None:
    if bus:
        bus.publish({"project_id": a["project_id"], "run_id": a["run_id"], "kind": "approval",
                     "event": event, "approval_id": a["id"], "gate": a["gate"], "status": a["status"],
                     "mode": a["mode"], "approval": a})


publish = _publish  # for callers that publish after their own commit (gates.questions)


def _agent_role(conn, project_id: str, agent_id: str | None) -> str | None:
    if not agent_id:
        return None
    row = conn.execute("SELECT role_id FROM agent WHERE project_id = ? AND id = ?",
                       (project_id, agent_id)).fetchone()
    return row["role_id"] if row else None


def _actor(kind: str, actor_id: str) -> dict:
    return {"actor_type": {"lead": "agent", "mcp": "mcp"}.get(kind, "human"), "actor_id": actor_id}


def _update(conn, project_id: str, approval_id: str, **fields) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE approval SET {cols} WHERE project_id = ? AND id = ?",
                 (*fields.values(), project_id, approval_id))


def _update_if(conn: sqlite3.Connection, project_id: str, approval_id: str, was: dict[str, str], **fields: Any) -> bool:
    """Write only while the row still has the values `was`: another decision may have landed since the caller read it.
    False when it did, and nothing is written."""
    cols, still = ", ".join(f"{k} = ?" for k in fields), "".join(f" AND {k} = ?" for k in was)
    return conn.execute(f"UPDATE approval SET {cols} WHERE project_id = ? AND id = ?{still}",
                        (*fields.values(), project_id, approval_id, *was.values())).rowcount == 1


def _too_late(approval_id: str) -> GateError:
    return GateError(409, "APPROVAL_NOT_OPEN", f"approval {approval_id} was decided or taken over meanwhile")


def show_verdict(conn, project_id: str, approval_id: str, verdict: dict | None, override: str | None) -> None:
    """Show the Discovery verdict of this moment on the sign gate, in the caller's transaction. Without a ready
    verdict the gate is an override, with an audit row: only the human decides it."""
    payload = get(conn, project_id, approval_id)["payload"] | {"verdict": verdict, "override": bool(override),
                                                                "override_reason": override}
    _update(conn, project_id, approval_id, payload=db.dumps(payload), **({"mode": "human"} if override else {}))
    if override:
        audit.record(conn, project_id, "marked override sign gate", "approval", approval_id, {"reason": override},
                     actor_type="moshpit", actor_id="moshpit")


# how each kind of signer reads the documents and gets their fingerprint
HOW_TO_READ = {"human": "read the brief, the architecture and the estimate on the Discovery page, and approve there",
               "lead": "call moshpit_approval_read({aid}), read it to the end, then decide again",
               "mcp": "call get_approval, read its documents, and pass its `seen` to decide"}


def _check_read_text(conn, project_id: str, approval_id: str, decider_kind: str, seen: dict[str, str] | None) -> None:
    """A signature covers only the text its signer read."""
    from moshpit.flow import discovery  # lazy: the flow imports this module
    from moshpit.safe_read import ReadError

    how = HOW_TO_READ[decider_kind].format(aid=approval_id)
    if seen is None:
        raise GateError(409, "NOT_READ", f"Sign what you have read: {how}.")
    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()[0]
    try:
        changed = discovery.changed_since(repo, seen)
    except (OSError, ReadError, GateError):
        raise GateError(422, "DOCS_UNREADABLE", "the brief, the architecture or the estimate cannot be read") from None
    if changed:
        again = "" if decider_kind == "human" else f" To sign: {how}."  # a person sees the page it came from
        raise GateError(409, "TEXT_CHANGED", "The text changed since you opened it. Read it again. "
                        f"Changed: {', '.join(changed)}.{again}")


def _verdict_gap(conn, project_id: str) -> tuple[str, str | None]:
    """(Discovery stage, why a signature now would be an override). The reason is None after a ready verdict, and
    for a project with no Discovery row."""
    row = conn.execute("SELECT stage, json_extract(verdict, '$.best') AS best FROM discovery WHERE project_id = ?",
                       (project_id,)).fetchone()
    if row is None or (row["stage"] == "ready" and row["best"] == 1):
        return "", None
    return row["stage"], "the last verdict is not yet" if row["best"] == 0 else "no verdict yet"


def withdraw_open_for_task(conn, project_id: str, task_id: str, gate: str, *, raised_by_role: str, actor_type: str,
                           actor_id: str, note: str) -> list[dict]:
    """Close the task's open gates of one kind that an agent of `raised_by_role` raised, inside the caller's
    transaction (no commit). A crew question (routing.is_crew_question) is never closed here: it waits for its answer.
    A gate with no side effect to run is the status change and its audit row. Returns the gates it closed; the
    caller publishes them after its commit."""
    rows = conn.execute("SELECT a.id FROM approval a JOIN agent g ON g.project_id = a.project_id AND g.id = a.agent_id"
                        " WHERE a.project_id = ? AND a.task_id = ? AND a.gate = ? AND a.status = 'open'"
                        " AND g.role_id = ? ORDER BY a.rowid", (project_id, task_id, gate, raised_by_role)).fetchall()
    closed = []
    for r in rows:
        if is_crew_question(gate, get(conn, project_id, r["id"])["payload"]):
            continue
        _update(conn, project_id, r["id"], status="withdrawn", decided_by=actor_id, decision_note=note,
                decided_at=db.now())
        audit.record(conn, project_id, "withdrawn approval", "approval", r["id"], {"note": note},
                     actor_type=actor_type, actor_id=actor_id)
        closed.append(get(conn, project_id, r["id"]))
    return closed


def github_main_open(conn, project_id: str) -> list:
    """The open card of GitHub's main: its row, or none."""
    return conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND task_id IS NULL AND gate = 'merge' AND status = 'open'"
        " AND json_extract(payload, '$.github_main') IS NOT NULL ORDER BY rowid", (project_id,)).fetchall()


def withdraw_github_main(conn, project_id: str, *, note: str) -> list[dict]:
    """Close the open card of GitHub's main, as `withdraw_merge_gates` does."""
    return _withdraw(conn, project_id, github_main_open(conn, project_id), note)


def withdraw_merge_gates(conn, project_id: str, task_id: str, *, note: str) -> list[dict]:
    """Close every merge gate of the task that is open or approved, whoever raised or decided it, inside the caller's
    transaction (no commit). Returns the gates it closed; the caller publishes them after its commit."""
    return _withdraw(conn, project_id, conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'merge'"
        " AND status IN ('open', 'approved') ORDER BY rowid", (project_id, task_id)).fetchall(), note)


def withdraw_gates_with_tests(conn, project_id: str, test_task: str, *, note: str) -> list[dict]:
    """Close the open merge gates that were checked with the tests of this test task, as `withdraw_merge_gates` does."""
    return _withdraw(conn, project_id, conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND gate = 'merge' AND status = 'open'"
        " AND json_extract(payload, '$.tests_with.task') = ? ORDER BY rowid", (project_id, test_task)).fetchall(), note)


def withdraw_change_gate(conn, project_id: str, approval_id: str, *, note: str) -> list[dict]:
    """Close the open card of an ordered scenario change, as `withdraw_merge_gates` does."""
    return _withdraw(conn, project_id, conn.execute(
        "SELECT id FROM approval WHERE project_id = ? AND id = ? AND status = 'open'", (project_id, approval_id)).fetchall(),
        note)


def _withdraw(conn, project_id: str, rows: list, note: str) -> list[dict]:
    for r in rows:
        _update(conn, project_id, r["id"], status="withdrawn", decided_by="moshpit", decision_note=note,
                decided_at=db.now())
        audit.record(conn, project_id, "withdrawn approval", "approval", r["id"], {"note": note},
                     actor_type="moshpit", actor_id="moshpit")
    return [get(conn, project_id, r["id"]) for r in rows]


# ---- raise ----

def raise_gate(conn: sqlite3.Connection, bus, project_id: str, gate: str, title: str, *,
               role: str | None = None, action: str | None = None, task_id: str | None = None,
               agent_id: str | None = None, run_id: str | None = None, request_id: str | None = None,
               payload: dict | None = None, expires_at: str | None = None, prompt: dict | None = None,
               new_role: dict | None = None, milestone_round: dict | None = None, defer: list | None = None,
               effects: Callable[[dict], None] | None = None) -> GateResult:
    """A gate fires. The engine picks who decides; deny creates no approval, auto approves at once.

    `defer` is a list: the caller owns the transaction. Nothing is committed or published here; the events
    are appended to the list as (event, approval) for the caller to publish after its own commit.
    `effects(approval)` runs for a gate approved at once, before "decided", as in `decide`; not with `defer`.
    `prompt` is a checked prompt change (prompt_edit.proposal), `new_role` a checked role (role_edit.proposal) and
    `milestone_round` the signature of a milestone round (flow/rounds.py: {number, lead_may}); a payload cannot carry
    any of them on its own."""
    if gate not in GATES:
        raise GateError(422, "UNKNOWN_GATE", f"unknown gate '{gate}'")
    payload = dict(payload or {})
    payload.pop("human_reason", None)  # only moshpit says why the human is needed: never a caller
    payload.pop("prompt", None)
    payload.pop("new_role", None)
    payload.pop("lead_rounds", None)  # moshpit's count, see lead_rejects
    payload.pop("lead_note", None)
    payload.pop("round", None)
    payload.pop("for_person", None)  # set when the lead's acceptance was passed to the human
    payload.pop("milestone_round", None)
    if milestone_round is not None:
        payload["milestone_round"] = milestone_round
    crew_question = is_crew_question(gate, payload)
    if crew_question:  # every crew question is classified: no kind, or one we do not know, is "not classified"
        payload["kind"] = known_kind(payload.get("kind"))
    role = role or _agent_role(conn, project_id, agent_id)
    policy, autonomy = load_policy(conn, project_id)
    # someone looks at these files, at a gate raised again, at a mobile check, at files that steer the test run, at
    # waived or changed scenarios, or at changes no reviewer read: no auto, no cover
    outside = gate == "merge" and ("human" if any(payload.get(k) for k in ("outside_owns", "reopened", "waived", *LEAD_WHEN_AUTONOMOUS))
                                   else "lead" if payload.get("since_review") else None)
    decision = decide_mode(policy, gate, role=role, action=action, autonomy=autonomy,
                           amount=payload.get("requested") if gate == "budget" else None, no_auto=outside or None)
    if gate == "merge" and decision.refused:  # the lead's own task: denied, nobody at all could merge it
        decision = Decision(decision.configured_mode, "human", decision.level, reason="the lead cannot decide its own")
        outside = "human"  # and no recorded decision answers it as the lead
    phase = payload.get("phase_id") if gate == "phase" else None
    if (autopilot.AUTOPILOT and phase in ("design", "discovery")
            # an auto or deny rule stays as written, and so does a lead rule of a supervised project
            and (decision.mode == "human" or decision.mode == "lead" and autonomy == "autonomous")):
        count, note = lead_rejects(conn, project_id, phase)
        limit, what = ((LEAD_REJECTIONS, "the design") if phase == "design"
                       else (autopilot.DISCOVERY_REJECTS, "Discovery"))
        if phase == "design":
            payload["round"] = count + 1
        if count >= limit:
            payload.update(lead_rounds=count, lead_note=note, human_reason=f"the lead rejected {what} {count} times")
    if new_role is not None:  # before human_only: more rights than the proposer has need a person
        payload["new_role"] = new_role
    autonomous = autonomy == "autonomous"
    payload.pop("person_refused", None)  # read from the record, never taken from a caller
    if releases_refused(conn, {"gate": gate, "project_id": project_id, "task_id": task_id, "payload": payload}):
        payload["person_refused"] = True
    if human_only(gate, payload, autonomous):
        decision = Decision(decision.configured_mode, "human", decision.level, reason="always the PO")
    if gate == "proposal" and not _round_of_a_person(payload):  # that one is the person's: the lead is not asked
        decision, why = settle_proposal(conn, project_id, decision, role=role, lead_role=policy.lead_role,
                                        autonomy=autonomy)
        if why:
            payload["human_reason"] = why
    if crew_question:
        decision, why = settle_question(conn, project_id, decision, kind=payload["kind"], role=role,
                                        lead_role=policy.lead_role, autonomy=autonomy)
        if why:
            payload["human_reason"] = why
    if prompt is not None:
        leads_own = policy.lead_role in (prompt["id"] if prompt["kind"] == "role" else None,
                                         _agent_role(conn, project_id, prompt["id"]))
        by_lead = role == policy.lead_role
        has_lead = conn.execute("SELECT 1 FROM agent WHERE project_id = ? AND role_id = ? AND def_status = 'active'",
                                (project_id, policy.lead_role)).fetchone() is not None
        decision = settle_prompt(decision, leads_own=leads_own, by_lead=by_lead, has_lead=has_lead)
        payload["prompt"] = {**prompt, "human": decision.mode == "human" and (leads_own or by_lead)}
    if task_id:
        tasks.get(conn, project_id, task_id)
    who = {"actor_type": "agent", "actor_id": agent_id} if agent_id else {"actor_type": "moshpit", "actor_id": "moshpit"}
    if decision.mode == "deny":
        audit.record(conn, project_id, "denied gate request", "gate", gate,
                     {"title": title, "action": action, "role": role, "task_id": task_id,
                      "refused": decision.refused, "reason": decision.reason}, **who)
        if defer is None:
            conn.commit()
        return GateResult("denied", None, decision)
    phase_id = None
    if gate == "phase":
        phase_id = phases.prepare_exit(conn, project_id, payload)
        payload["phase_id"] = phase_id
    covered = None
    if decision.mode in ("human", "lead") and not human_only(gate, payload, autonomous) and not outside:
        covered = _covered(conn, project_id, gate, action, task_id, payload)
        if covered:
            payload["covered_by"] = covered[0]["id"]
    aid = f"AP-{db.next_id(conn, project_id, 'approval')}"
    auto = decision.mode == "auto" or covered is not None
    by, kind, note = ("moshpit", "auto", "automatic by gate policy")
    if covered:  # the lead answers it from a recorded PO decision and says which one; the question is cut at a
        # word (the 300 limit the agent relays use), the answer stays whole so the lead reads the full decision
        d, entry = covered
        by, kind, note = ("lead", "lead", f"covered by {d['id']} ({entry}): "
                         f"{cut_words(d['question'], 300, d['id'])} -> {d['answer']}")
    ts = db.now()
    conn.execute(
        "INSERT INTO approval (project_id, id, uid, gate, title, task_id, agent_id, run_id, request_id,"
        " payload, configured_mode, mode, status, decided_by, decider_kind, decision_note, created_at,"
        " decided_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (project_id, aid, db.new_uid(), gate, title, task_id, agent_id, run_id, request_id, db.dumps(payload),
         decision.configured_mode, "human" if decision.mode == "human" else decision.mode,
         "approved" if auto else "open", by if auto else None, kind if auto else None,
         note if auto else None, ts, ts if auto else None, expires_at))
    audit.record(conn, project_id, "raised approval", "approval", aid,
                 {"gate": gate, "title": title, "configured_mode": decision.configured_mode,
                  "mode": decision.mode, "level": decision.level, "action": action}, **who)
    if phase_id and "milestone_design" not in payload:  # a round's design moves no phase
        phases.mark_at_gate(conn, project_id, phase_id, aid)
    a = get(conn, project_id, aid)
    if auto:
        audit.record(conn, project_id, "approved approval", "approval", aid,
                     {"decider_kind": kind, **({"covered_by": covered[0]["id"]} if covered else {})},
                     actor_type="moshpit", actor_id="moshpit")
        with audit.approved(*audit.decider_of(a)):
            _side_effects_approved(conn, bus, a, "moshpit", "moshpit")
    if defer is not None:
        defer.append(("created", a))
        if auto:
            defer.append(("decided", get(conn, project_id, aid)))
        return GateResult("approved" if auto else "pending", get(conn, project_id, aid), decision)
    conn.commit()
    _publish(bus, "created", a)
    if auto:
        _announce_decided(conn, bus, get(conn, project_id, aid), effects)
    return GateResult("approved" if auto else "pending", get(conn, project_id, aid), decision)


def _covered(conn, project_id: str, gate: str, action: str | None, task_id: str | None, payload: dict):
    """The recorded PO decision that covers this gate, if any (gates/cover.py)."""
    from moshpit.flow import po
    from moshpit.gates import cover
    from moshpit.safe_read import ReadError

    if gate not in cover.COVERABLE or (gate == "spec" and payload.get("changed")):
        return None  # a changed spec is always reviewed again
    row = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()
    if not row or not row["repo_path"]:
        return None
    try:
        decisions = po.list_decisions(row["repo_path"])
    except (OSError, ReadError):  # an unreadable decisions file covers nothing
        return None
    # Only covers recorded through decide count; a Covers line written into the file by hand or by a merged
    # branch has no audit row and covers nothing.
    real = {(r["object_id"], json.loads(r["detail"] or "{}").get("covers")) for r in conn.execute(
        "SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = 'recorded decision'"
        " AND object_type = 'decision'", (project_id,))}
    decisions = [d for d in decisions if (d["id"], d.get("covers")) in real]
    return cover.covering_decision(decisions, gate, action=action, task_id=task_id, item_id=payload.get("item_id"))


# ---- a person's no to a spec ----

def refusals(conn, pid: str, tid: str) -> list[tuple[int, bool]]:
    """(audit row, by a person) for each no to the spec of this task that still stands, newest decision first. A person
    says no by rejecting (the control MCP acts for one) or by reversing an approval. A person's no ends with a person's
    yes to a card that holds the task; an agent's no also ends with an agent's yes."""
    out: list[tuple[int, bool]] = []
    overturned: set[str] = set()  # cards whose decision a person reversed
    agent_yes = False
    for r in conn.execute(
            "SELECT e.id, e.object_id, e.action, e.detail FROM audit_event e JOIN approval a ON a.project_id ="
            " e.project_id AND a.id = e.object_id WHERE e.project_id = ?1 AND e.object_type = 'approval' AND a.gate ="
            " 'spec' AND e.action IN ('approved approval', 'rejected approval', 'reversed approval') AND (a.task_id = ?2"
            " OR EXISTS (SELECT 1 FROM json_each(a.payload, '$.held_tasks') WHERE value = ?2)) ORDER BY e.id DESC",
            (pid, tid)):
        detail = json.loads(r["detail"] or "{}")
        person = detail.get("decider_kind") in ("human", "mcp")
        if r["action"] == "reversed approval":
            overturned.add(r["object_id"])
            if detail.get("previous_status") == "approved":
                out.append((r["id"], True))
        elif r["object_id"] in overturned:
            continue
        elif r["action"] == "approved approval":
            if person:
                break
            agent_yes = True
        elif person or not agent_yes:
            out.append((r["id"], person))
    return out


def _released(a: dict) -> list[str]:
    """The tasks that a yes to this spec card releases."""
    p = _payload(a)
    return (p.get("held_tasks") or []) if p.get("changed") else [a["task_id"]] if a["task_id"] else []


def releases_refused(conn, a: dict) -> bool:
    """A yes to this spec card, or its withdrawal, releases a task that a person said no to."""
    if a["gate"] != "spec":
        return False
    pid = a["project_id"]
    for tid in _released(a):
        row = conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
        if row and row["status"] == "spec" and any(person for _, person in refusals(conn, pid, tid)):
            return True
    return False


# ---- side effects of a decision ----

def _side_effects_approved(conn, bus, a: dict, actor_type: str, actor_id: str) -> None:
    if a["gate"] == "phase":
        phases.on_approved(conn, a, actor_type, actor_id)
    elif is_prompt_change(a):  # a failure refuses the decision: the caller rolls back and the gate stays open
        prompt_edit.apply_proposal(conn, a, actor_type=actor_type, actor_id=actor_id)
    elif is_role_change(a):
        role_edit.apply(conn, {**a, "payload": _payload(a)}, actor_type=actor_type, actor_id=actor_id)
    elif a["gate"] == "spec" and _sent_back_in_pass(conn, a) is not None:
        pass  # the lead sent this spec back in this pass: its other approvals release nothing
    elif a["gate"] == "spec" and _payload(a).get("changed"):  # a replan changed the spec
        p = _payload(a)
        for tid in p.get("held_tasks") or []:
            if tasks.get(conn, a["project_id"], tid)["status"] == "spec":
                out = tasks.apply_transition(conn, a["project_id"], tid, "ready", actor_type=actor_type,
                                             actor_id=actor_id, note=f"changed spec approved in {a['id']}", via="gate")
                tasks.publish_task(bus, a["project_id"], out)
        _approve_spec(conn, a, p["item_id"])
    elif a["gate"] == "spec" and a["task_id"]:
        t = tasks.get(conn, a["project_id"], a["task_id"])
        if t["status"] == "spec":
            out = tasks.apply_transition(conn, a["project_id"], a["task_id"], "ready", actor_type=actor_type,
                                         actor_id=actor_id, note=f"spec approved in {a['id']}", via="gate")
            tasks.publish_task(bus, a["project_id"], out)
            if t["item_id"]:  # the spec of the item is approved at the current commit
                _approve_spec(conn, a, t["item_id"])


def is_prompt_change(a: dict) -> bool:
    return a["gate"] == "role" and "prompt" in _payload(a)


def is_role_change(a: dict) -> bool:
    return a["gate"] == "role" and "new_role" in _payload(a)


def saves_a_file(a: dict) -> bool:
    """An approval of this writes to the project repo, so only the moshpit UI, the lead or the gate rules give one."""
    return is_prompt_change(a) or is_role_change(a)


def _payload(a: dict) -> dict:
    p = a.get("payload")
    return json.loads(p) if isinstance(p, str) else (p or {})


def spec_sha(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _approve_spec(conn, a: dict, item: str) -> None:
    pid = a["project_id"]
    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()[0]
    conn.execute("UPDATE spec SET status = 'approved', approved_commit = ? WHERE project_id = ? AND item_id = ?",
                 (_head(repo), pid, item))
    if row := conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone():
        # who approved which text: a change of project tests can rest on a spec only a person approved
        audit.record(conn, pid, "approved spec", "spec", item,
                     {"approval": a["id"], "by": a.get("decider_kind"), "sha": spec_sha(row["body"])},
                     actor_type="moshpit", actor_id="moshpit")


def _head(repo: str) -> str | None:
    r = subprocess.run(["git", "-C", repo, *no_programs(repo), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True,
                       env=host_env(repo))
    return r.stdout.strip() if r.returncode == 0 else None


def _check_withdraw_safe(a: dict) -> None:
    """Refuse a withdraw that cannot be undone cleanly. The gate stays open."""
    if a["gate"] != "spec":
        return
    p = _payload(a)
    if p.get("kind") == "scenarios":
        raise GateError(409, "WITHDRAW_NOT_SAFE", "scenarios cannot be withdrawn: ask for changes so they are "
                        "written again, or waive them")
    if not p.get("changed"):
        raise GateError(409, "WITHDRAW_NOT_SAFE", "a spec with no approved text yet cannot be withdrawn: ask for "
                        "changes so the planner fixes the spec")
    if not p.get("previous"):
        raise GateError(409, "WITHDRAW_NOT_SAFE", "there is no approved text to go back to: ask for changes so the "
                        "planner fixes the spec")


def _side_effects_withdrawn(conn, bus, a: dict, actor_type: str, actor_id: str) -> Callable[[], None] | None:
    """A gate that should never have existed. No replan, no message to an agent. Only the state the gate
    itself changed is put back: tasks a changed spec gate held return to ready, a phase at its gate goes back to active.
    Returns a step to run after the commit (the spec file and its git commit), or None."""
    after = None
    if a["gate"] == "phase":
        phases.on_rejected(conn, a, actor_type, actor_id)
    elif a["gate"] == "spec" and _payload(a).get("changed"):
        p, pid = _payload(a), a["project_id"]
        prev: Any = p.get("previous")
        row = conn.execute("SELECT body, status FROM spec WHERE project_id = ? AND item_id = ?",
                           (pid, p["item_id"])).fetchone()
        # Restore only while the spec is still this gate's text. If it changed again, a newer gate owns it.
        own = row and row["status"] == "draft" and ("changed_body" not in p or row["body"] == p["changed_body"])
        if own:  # the item keeps its last approved spec: database row and file
            conn.execute("UPDATE spec SET body = ?, status = 'approved', approved_commit = ? WHERE project_id = ?"
                         " AND item_id = ?", (prev["body"], prev["approved_commit"], pid, p["item_id"]))
            repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()[0]
            name = f"{p['item_id']}.md"
            rel = f".moshpit/specs/{name}"

            def after() -> None:
                from moshpit.flow.gitio import commit_paths
                try:
                    write_bytes_under(repo, (".moshpit", "specs"), name, prev["body"].encode())
                    commit_paths(repo, [rel], f"Restore spec {p['item_id']} (changed spec withdrawn)")
                except Exception:  # the database is already right; the file or git step can be redone by hand
                    log.exception("could not restore %s after withdrawing %s", rel, a["id"])
        if own:
            for tid in p.get("held_tasks") or []:
                if tasks.get(conn, pid, tid)["status"] == "spec":
                    out = tasks.apply_transition(conn, pid, tid, "ready", actor_type=actor_type, actor_id=actor_id,
                                                 note=f"changed spec withdrawn in {a['id']}", via="gate")
                    tasks.publish_task(bus, pid, out)
    return after


def _side_effects_rejected(conn, bus, a: dict, actor_type: str, actor_id: str) -> None:
    if a["gate"] == "phase":
        phases.on_rejected(conn, a, actor_type, actor_id)
    elif a["gate"] == "spec":
        _take_back(conn, bus, a, actor_type, actor_id)


# ---- decide ----

# What a merge gate can carry that only a person may decide
MERGE_HUMAN_KEYS = ("dependency_files", "gates_changed", "config_changed", "mobile_checked", "test_setup", "github_main",
                    "waived", "scenario_changes")
LEAD_WHEN_AUTONOMOUS = ("mobile_checked", "test_setup", "scenario_changes")  # the lead's in an autonomous project, never automatic
LEAD_REJECTIONS = 2  # design gates the lead may reject before the next one is the person's


def lead_rejects(conn, pid: str, phase: str) -> tuple[int, str | None]:
    """How many gates of `phase` the lead rejected since a person last decided one, asked for design changes or sent
    Discovery back, and the note of the newest of them. A person's own reject is never counted."""
    rows = conn.execute(
        "SELECT e.action, e.actor_type, e.detail FROM audit_event e LEFT JOIN approval a ON e.object_type = 'approval'"
        " AND a.project_id = e.project_id AND a.id = e.object_id WHERE e.project_id = ?1 AND"
        " (e.action = CASE ?2 WHEN 'design' THEN 'requested design changes' WHEN 'discovery' THEN 'sent back discovery'"
        " END OR (a.gate = 'phase' AND json_extract(a.payload, '$.phase_id') = ?2 AND e.action IN"
        " ('approved approval', 'rejected approval', 'withdrawn approval', 'reversed approval')))"
        " ORDER BY e.id DESC", (pid, phase))
    notes: list[str | None] = []
    for r in rows:
        if r["actor_type"] == "human":
            break
        detail = json.loads(r["detail"] or "{}")
        if r["action"] == "rejected approval" and detail.get("decider_kind") == "lead":
            notes.append(detail.get("note"))
    return len(notes), notes[0] if notes else None


def human_only(gate: str, payload: dict, autonomous: bool = False) -> bool:
    """A card of the chat, a proposal the lead passed on, new dependencies (D-29), blocking PO questions, a design or
    Discovery gate after the lead's rejections, a spec card that holds a task a person refused, a merge with scenarios a person waived and a merge that changes the
    project's own setup (merge_guard.config_changes) always go to the
    human (the PO), whatever the rules and the autonomy mode say. Only the human can decide them. A merge that went
    through the mobile check, changes files that steer the test run or changes scenarios of an earlier item, is the
    human's too, unless `autonomous` (the
    project is autonomous and the lead or moshpit asks): then it is the lead's.

    A question or stuck gate whose payload has a `kind` key follows its kind (gates/routing.py), with or without a
    question text: only how, what and why may go to an agent seat, a blocking one included ("blocking" means the asker
    waits, not that the human must answer). Any other kind, a missing value included, is the human's. A payload with
    no `kind` key keeps the old rule."""
    if gate in ANSWERABLE and "kind" in payload:
        return classify(payload["kind"]).to_human
    if gate == "role":  # a prompt change the lead may not decide (routing.settle_prompt), or a role that needs a person
        return bool((payload.get("prompt") or {}).get("human") or (payload.get("new_role") or {}).get("why_person"))
    if gate == "proposal" and _round_of_a_person(payload):
        return True
    if gate == "spec" and payload.get("person_refused"):  # only a person takes back a person's no (flow/plan.py)
        return True
    return (gate in ("dependency", "scenario_change") or (gate == "proposal" and bool(payload.get("for_person") or payload.get("card"))) or (gate == "question" and bool(payload.get("blocking")))
            or (gate == "phase" and bool(payload.get("override") or payload.get("lead_rounds")))
            or (gate == "merge" and (any(payload.get(k) for k in MERGE_HUMAN_KEYS
                                         if not (autonomous and k in LEAD_WHEN_AUTONOMOUS))
                                     or bool(payload.get("reopened")) and payload.get("lead_may") is not True)))


def _round_of_a_person(payload: dict) -> bool:
    """The signature of a milestone round that moshpit does not leave to the lead. Fails closed."""
    return "milestone_round" in payload and payload["milestone_round"].get("lead_may") is not True


def _check_open(conn, bus, a: dict) -> None:
    if a["status"] != "open":
        raise GateError(409, "APPROVAL_NOT_OPEN", f"approval {a['id']} is {a['status']}, not open")
    if a["expires_at"] and a["expires_at"] <= db.now():
        expire_due(conn, bus, a["project_id"])
        raise GateError(409, "APPROVAL_NOT_OPEN", f"approval {a['id']} has expired")


def _check_lead(conn, a: dict, lead_agent_id: str) -> None:
    pid = a["project_id"]
    policy, _ = load_policy(conn, pid)
    if _agent_role(conn, pid, lead_agent_id) != policy.lead_role:
        raise GateError(403, "NOT_LEAD", f"agent '{lead_agent_id}' is not the lead agent")
    task_role = conn.execute("SELECT role_id FROM task WHERE project_id = ? AND id = ?", (pid, a["task_id"])).fetchone()
    if (a["agent_id"] == lead_agent_id or _agent_role(conn, pid, a["agent_id"]) == policy.lead_role
            or a["gate"] == "merge" and task_role and task_role[0] == policy.lead_role):  # moshpit asks for a merge
        raise GateError(403, "SELF_APPROVAL", "the lead agent cannot decide its own request")
    if a["mode"] != "lead":
        why = _payload(a).get("human_reason")
        escalated = f"; it went to the human because {why}" if a["escalated"] and why else ""
        raise GateError(403, "NOT_LEAD_MODE",
                        f"approval {a['id']} is not set to be decided by the lead agent{escalated}")


def _announce_decided(conn, bus, a: dict, effects: Callable[[dict], None] | None) -> None:
    """Run what the decision does, then publish "decided" with the approval as it is now (a failed step shows)."""
    try:
        if effects:
            effects(a)
    finally:  # the decision is committed: it is announced also when an effect fails
        with contextlib.suppress(sqlite3.Error, GateError):  # not readable now: the earlier read goes out
            a = get(conn, a["project_id"], a["id"])
        _publish(bus, "decided", a)


def decide(conn: sqlite3.Connection, bus, project_id: str, approval_id: str, outcome: str, *,
           decider_kind: str, decider_id: str, note: str | None = None, answer=None,
           reason: str | None = None, effects: Callable[[dict], None] | None = None,
           inside_scope: bool | None = None, to_person: bool = False, seen: dict[str, str] | None = None,
           until: str | None = None) -> dict:
    """`until`: with outcome hold, the task a merge gate waits for. `seen` is the fingerprint of the brief, the architecture and the estimate the signer read
    (discovery.fingerprint); an approval of the Discovery gate needs it.

    `effects(approval)` is what the caller does with the decision. It runs before "decided" is published, so who
    reloads on that event reads the result, for example the recorded decisions. outcome: approve, reject, answer or withdraw (a gate raised by mistake; no flow effects). decider_kind: human, lead (a reviewer counts as human in v0) or mcp
    (an outside agent through the control MCP; the caller checks `mcp_can_decide`; `reason` is required)."""
    if outcome not in OUTCOMES:
        raise GateError(422, "UNKNOWN_OUTCOME", f"outcome must be one of {', '.join(OUTCOMES)}")
    if decider_kind not in ("human", "lead", "mcp"):
        raise GateError(422, "UNKNOWN_DECIDER", "decider_kind must be human, lead or mcp")
    if decider_kind == "mcp" and not (reason or "").strip():
        raise GateError(422, "REASON_REQUIRED", "a decision through MCP needs a reason")
    a = get(conn, project_id, approval_id)
    _check_open(conn, bus, a)
    if outcome == "answer" and a["gate"] not in ANSWERABLE:
        raise GateError(422, "NOT_A_QUESTION", "only questions (stuck and question gates) can be answered")
    if outcome == "answer" and answer is None:
        raise GateError(422, "ANSWER_REQUIRED", "an answer is required")
    if outcome == "withdraw" and decider_kind == "lead":
        raise GateError(403, "LEAD_CANNOT_WITHDRAW", "the lead agent rejects or escalates; only a human withdraws a gate")
    if outcome == "withdraw":
        _check_withdraw_safe(a)
    if outcome == "hold":
        if a["gate"] != "merge" or not a["task_id"]:
            raise GateError(422, "HOLD_MERGE_ONLY", "only a merge is held")
        db.begin_write(conn)  # two holds at once must not make a cycle
        until = merge_hold.check(conn, project_id, a["task_id"], until)
    lead_in_autonomy = decider_kind == "lead" and load_policy(conn, project_id)[1] == "autonomous"
    if decider_kind in ("lead", "mcp") and outcome != "withdraw" and human_only(a["gate"], a["payload"], lead_in_autonomy):
        raise GateError(403, "HUMAN_ONLY", f"approval {approval_id} is always the human's call; "
                        "only a human can decide it")
    if decider_kind == "mcp" and outcome != "withdraw" and a["gate"] == "proposal":
        raise GateError(403, "HUMAN_ONLY", "a proposal is decided in the moshpit UI or by the lead agent")
    if decider_kind == "mcp" and outcome != "withdraw" and saves_a_file(a):
        raise GateError(403, "HUMAN_ONLY", "a prompt or role change is decided in the moshpit UI or by the lead agent")
    if decider_kind == "lead":
        _check_lead(conn, a, decider_id)
        if not (note or "").strip():
            raise GateError(422, "NOTE_REQUIRED", "a lead decision needs a reason")
        if outcome == "approve" and a["gate"] == "budget":
            policy, _ = load_policy(conn, project_id)
            over = decide_mode(policy, "budget", amount=a["payload"].get("requested"), autonomy="supervised")
            if over.configured_mode == "lead" and over.mode == "human":
                raise GateError(403, "OVER_CAP", "the raise is above the budget cap; a human must decide")
    # after the checks on who may decide: only one who may is told to answer instead
    if outcome == "approve" and is_crew_question(a["gate"], a["payload"]):
        raise GateError(422, "ANSWER_OR_REJECT", "This is a question. Answer it with moshpit_answer."
                        if decider_kind == "lead" else "This is a question: answer it or reject it.")
    if decider_kind == "lead" and outcome == "approve" and a["gate"] == "proposal":
        if inside_scope is None:
            raise GateError(422, "SCOPE_REQUIRED", "say inside_scope: true if this stays inside the agreed scope and "
                            "cost and changes no earlier decision of the person, else false")
        if "milestone_round" in a["payload"]:  # only raise_gate's own argument sets it: moshpit judged the texts
            why = None if inside_scope else SAID_OUTSIDE
        else:
            why = why_for_the_human(a["payload"], inside_scope=inside_scope)
        if why and not to_person:  # the lead chooses knowingly: a harmless word must not call a person by chance
            raise GateError(409, "GOES_TO_A_PERSON", f"This would go to a person, because {why}. Turn it down with a "
                            "reason, or send it again with to_person true.")
        if why or to_person:
            return escalate(conn, bus, project_id, approval_id, decider_id=decider_id, for_person=why,
                            note=f"The lead would accept it (inside_scope {str(inside_scope).lower()}): {note}")
    if outcome == "approve" and a["gate"] == "phase" and a["payload"].get("phase_id") == "discovery":
        db.begin_write(conn)  # no write of a document lands between the check and the signature
        stage, gap = _verdict_gap(conn, project_id)
        # before Discovery starts there is no verdict to wait for: an agent's decision is not refused there
        if gap and decider_kind != "human" and stage != "not_started":
            raise GateError(403, "NOT_READY", "Discovery has no ready verdict; only a human can sign it")
        _check_read_text(conn, project_id, approval_id, decider_kind, seen)
        if gap and decider_kind == "human" and not a["payload"].get("override"):  # a gate left from before
            show_verdict(conn, project_id, approval_id, a["payload"].get("verdict"), gap)
    if outcome == "approve" and a["gate"] == "phase" and a["payload"].get("phase_id") == "design":
        _check_design_screens(conn, project_id, a["payload"].get("version"))
    if decider_kind != "human" and outcome in ("approve", "withdraw") and a["gate"] == "spec":
        db.begin_write(conn)  # a no given on another card lands before this check or after the release
        if releases_refused(conn, a):
            conn.rollback()
            pass_on = ": pass it on with moshpit_escalate" if decider_kind == "lead" else ""
            raise GateError(403, "HUMAN_ONLY", f"approval {approval_id} holds a task that a person refused; only a "
                            f"human can release it{pass_on}")
    status = OUTCOMES[outcome]
    was = {"status": "open", "mode": "lead"} if decider_kind == "lead" else {"status": "open"}
    if not _update_if(conn, project_id, approval_id, was, status=status, decided_by=decider_id, decider_kind=decider_kind,
                      decision_note=note, answer=db.dumps(answer) if outcome == "answer" else None, decided_at=db.now()):
        raise _too_late(approval_id)
    actor = _actor(decider_kind, decider_id)
    audit.record(conn, project_id, f"{status} approval", "approval", approval_id,
                 {"decider_kind": decider_kind, "note": note,
                  **({"inside_scope": inside_scope} if a["gate"] == "proposal" and inside_scope is not None else {}),
                  **({"reason": reason} if decider_kind == "mcp" else {})}, **actor)
    a = get(conn, project_id, approval_id)
    if outcome == "hold":
        merge_hold.store(conn, project_id, a["task_id"], str(until), gate_id=approval_id, by=decider_id, note=note)
        audit.record(conn, project_id, "merge held", "task", a["task_id"], {"until": until, "note": note}, **actor)
    unparked = _unpark(conn, a, **actor)  # first: what the decision does expects the task where it was
    with audit.approved(decider_kind, decider_id):
        if status == "approved":
            _side_effects_approved(conn, bus, a, **actor)
        elif status == "rejected":
            _side_effects_rejected(conn, bus, a, **actor)
        after = _side_effects_withdrawn(conn, bus, a, **actor) if status == "withdrawn" else None
    conn.commit()
    if unparked:
        tasks.publish_task(bus, project_id, unparked)
    if after:
        after()
    _announce_decided(conn, bus, a, effects)
    return a


def _unpark(conn, a: dict, actor_type: str, actor_id: str) -> dict | None:
    """The question of a task that an escalation parked is decided: the task goes back to what it was. It stays stuck
    while another escalated question of it is open, and while its work is stopped. No commit; returns the task when it
    moved."""
    pid, tid = a["project_id"], a["task_id"]
    if not tid or not answered_but_parked(conn, pid, tid) or stops.work_stopped_at(conn, pid, tid):
        return None
    before = tasks.get(conn, pid, tid)["status_before_stuck"]
    for to in ("building", "review") if before == "review" else ("building",):
        out = tasks.apply_transition(conn, pid, tid, to, actor_type=actor_type, actor_id=actor_id,
                                     note=f"answered {a['id']}", via=UNPARKED_VIA)
    return out


def answered_but_parked(conn, pid: str, tid: str) -> bool:
    """An escalation parked the task and no escalated question of it is open any more."""
    return parked_by_escalation(conn, pid, tid) and not conn.execute(
        "SELECT 1 FROM approval WHERE project_id = ? AND task_id = ? AND status = 'open' AND escalated = 1",
        (pid, tid)).fetchone()


def parked_by_escalation(conn, pid: str, tid: str) -> bool:
    """The task is stuck because the lead's escalation parked it."""
    if tasks.get(conn, pid, tid)["status"] != "stuck":
        return False
    for r in conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND"
                          " object_id = ? AND action = 'changed task status' ORDER BY id DESC", (pid, tid)):
        d = json.loads(r["detail"] or "{}")
        if d.get("to") == "stuck":
            return d.get("via") == "gate"  # only an escalation makes a task stuck through a gate
    return False


def _check_design_screens(conn, pid: str, version: int | None) -> None:
    """A gate outlives a change of its files: what is approved must still have screens."""
    from moshpit.flow import design  # not at import time: it imports the gates

    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()[0]
    v = version or design.current_version(conn, pid) or 0
    if not design.read_screens(repo, v):
        raise GateError(409, "NO_DESIGN", f"design v{v} has no screens now: nothing to approve. Reject or withdraw it.")


# ---- reverse, take over, escalate, expire ----

def _lead_passes(conn, pid: str, *, hold: bool = False):
    """What the lead decided about each spec since a person decided a spec or started the planner; with `hold`, only a
    person's decision on that same spec ends it. Builder plans have no item and are left out. Returns (passes with a
    reject before the latest one, note of the latest pass if it has a reject, spec of the newest reject when that is
    the first of its pass, approvals of the latest pass)."""
    rows = conn.execute(
        "SELECT e.id, e.object_id, e.action, e.actor_type, e.detail, json_extract(a.payload, '$.item_id') AS item,"
        " (SELECT MIN(r.id) FROM audit_event r WHERE r.project_id = e.project_id AND r.object_type = 'approval' AND"
        " r.object_id = a.id AND r.action = 'raised approval') AS raised"
        " FROM audit_event e LEFT JOIN approval a ON e.object_type = 'approval' AND a.project_id = e.project_id"
        " AND a.id = e.object_id WHERE e.project_id = ? AND (e.action = 'started planning'"
        " OR (a.gate = 'spec' AND json_extract(a.payload, '$.item_id') IS NOT NULL AND"
        " json_extract(a.payload, '$.kind') IS NOT 'scenarios' AND e.action IN"
        " ('approved approval', 'rejected approval', 'withdrawn approval', 'reversed approval')))"
        " ORDER BY e.id DESC", (pid,))
    since = []  # what the lead decided, newest first
    decided = set()  # specs that a person decided, going back
    for r in rows:
        if r["actor_type"] != "human":
            if r["item"] not in decided:
                since.append(r)
        elif hold:
            decided.add(r["item"])
        else:
            break
    before: dict[str, int] = {}  # passes with a reject before the spec's latest pass
    began: dict[str, int] = {}  # the first decision of the spec's latest pass
    notes: dict[str, str | None] = {}  # of the latest pass, if it has a reject; the spec rejected last at the end
    made: dict[str, list[str]] = {}  # the approvals decided in the spec's latest pass
    new = None  # the spec of the newest reject, when that reject is the first one of its pass
    for r in reversed(since):
        item, detail = r["item"], json.loads(r["detail"] or "{}")
        rejected = r["action"] == "rejected approval" and detail.get("decider_kind") == "lead"
        if not rejected and r["action"] != "approved approval":
            continue
        if (r["raised"] or 0) > began.get(item, -1):
            before[item] = before[item] + 1 if item in notes else 0
            began[item] = r["id"]
            notes.pop(item, None)
            made[item] = []
        made[item].append(r["object_id"])
        if rejected:
            new = None if item in notes else item
            notes.pop(item, None)
            notes[item] = detail.get("note")
    return before, notes, new, made


def _sent_back_in_pass(conn, a: dict) -> list[str] | None:
    """The approvals of the lead's latest pass over this spec, if it has a reject, else None."""
    item = _payload(a).get("item_id")
    _, notes, _, made = _lead_passes(conn, a["project_id"], hold=True)
    return made[item] if item in notes else None


def _take_back(conn, bus, a: dict, actor_type: str, actor_id: str) -> None:
    """The lead sent a spec back after another approval of the same pass released tasks: they wait again. A task that
    a builder has started goes on, and an audit row says so."""
    pid, released = a["project_id"], _sent_back_in_pass(conn, a) or []
    for other in (get(conn, pid, aid) for aid in released):
        for tid in _payload(other).get("held_tasks") or [other["task_id"]]:
            status = tasks.get(conn, pid, tid)["status"] if tid else None
            if status in ("building", "review", "stuck"):  # it goes on; the person finds it in the record
                audit.record(conn, pid, "spec sent back after its build started", "task", tid,
                             {"approval": a["id"]}, actor_type=actor_type, actor_id=actor_id)
            if status == "ready":
                conn.execute("UPDATE task SET status = 'spec' WHERE project_id = ? AND id = ?", (pid, tid))
                audit.record(conn, pid, "changed task status", "task", tid,
                             {"from": "ready", "to": "spec", "note": f"spec sent back in {a['id']}", "via": "gate"},
                             actor_type=actor_type, actor_id=actor_id)
                tasks.publish_task(bus, pid, tasks.get(conn, pid, tid))
    if released:
        conn.execute("UPDATE spec SET status = 'draft', approved_commit = NULL WHERE project_id = ? AND item_id = ?",
                     (pid, _payload(a)["item_id"]))


def lead_spec_rounds(conn, pid: str) -> tuple[int, int, str | None, str | None]:
    """In how many passes the lead sent the same spec back since a person decided a spec or started the planner: the
    most passes of one spec. A spec has an approval for each task, so a new pass
    begins only with an approval that was raised after the first decision of the pass before, and it counts once if
    anything in it was rejected. A pass without a reject sets the spec to zero. Also how many specs have that many when
    the newest reject made it so, else 0, and the spec and note of the newest reject of such a spec. A set of
    acceptance scenarios is not a spec."""
    before, notes, new, _ = _lead_passes(conn, pid)
    if not notes:
        return 0, 0, None, None
    passes = {item: before[item] + 1 for item in notes}
    most = max(passes.values())
    at_most = list(passes.values()).count(most) if new and passes.get(new) == most else 0
    spec = next(i for i in reversed(notes) if passes[i] == most)
    return most, at_most, spec, notes[spec]


def specs_sent_back(conn, pid: str) -> list[str]:
    """The roadmap items with a spec that is not approved and whose newest spec gate was rejected."""
    return [item for item, _ in sent_back_notes(conn, pid)]


def sent_back_notes(conn, pid: str) -> list[tuple[str, str]]:
    """Each spec that is sent back, with the note of the reject."""
    _, held, _, _ = _lead_passes(conn, pid, hold=True)  # sent back in the latest pass, and no newer writing waits
    newest = {r["item"]: r for r in conn.execute(
        "SELECT json_extract(payload, '$.item_id') AS item, status, decision_note FROM approval WHERE project_id = ?"
        " AND gate = 'spec' AND json_extract(payload, '$.kind') IS NOT 'scenarios' ORDER BY rowid", (pid,))}
    return [(r[0], held.get(r[0]) or newest[r[0]]["decision_note"] or "No note given.") for r in conn.execute(
        "SELECT i.id FROM roadmap_item i LEFT JOIN spec s ON s.project_id = i.project_id AND s.item_id = i.id"
        " WHERE i.project_id = ? AND s.status IS NOT 'approved' ORDER BY i.rowid", (pid,))
        if r[0] in newest and (newest[r[0]]["status"] == "rejected"
                               or r[0] in held and newest[r[0]]["status"] == "approved")]


def reverse(conn, bus, project_id: str, approval_id: str, *, decider_id: str, note: str | None = None) -> dict:
    """A human overturns a lead, reviewer or auto decision. The original decider stays on the record."""
    a = get(conn, project_id, approval_id)
    if a["status"] not in ("approved", "rejected") or a["decider_kind"] not in ("lead", "reviewer", "auto", "mcp"):
        raise GateError(409, "NOT_REVERSIBLE",
                        "only approved or rejected lead, reviewer, auto or mcp decisions can be reversed")
    if a["status"] == "approved" and is_role_change(a):
        raise GateError(409, "NOT_REVERSIBLE", "the role file is saved: change it in the project repo")
    if not _update_if(conn, project_id, approval_id, {"status": a["status"]}, status="reversed"):
        raise GateError(409, "NOT_REVERSIBLE", f"approval {approval_id} was reversed meanwhile")
    audit.record(conn, project_id, "reversed approval", "approval", approval_id,
                 {"previous_status": a["status"], "decider_kind": a["decider_kind"],
                  "decided_by": a["decided_by"], "note": note}, actor_type="human", actor_id=decider_id)
    new = get(conn, project_id, approval_id)
    if a["status"] == "approved":
        if is_prompt_change(a):
            prompt_edit.undo_proposal(conn, a, actor_id=decider_id)
        elif a["gate"] == "phase":
            phases.on_reversed(conn, a, "human", decider_id)
        elif a["gate"] == "spec":
            for tid in _released(a):
                if tasks.get(conn, project_id, tid)["status"] == "ready":  # work has not started: back to spec
                    conn.execute("UPDATE task SET status = 'spec' WHERE project_id = ? AND id = ?", (project_id, tid))
                    audit.record(conn, project_id, "changed task status", "task", tid,
                                 {"from": "ready", "to": "spec", "note": "spec approval reversed", "via": "gate"},
                                 actor_type="human", actor_id=decider_id)
                    tasks.publish_task(bus, project_id, tasks.get(conn, project_id, tid))
    elif a["status"] == "rejected" and a["gate"] == "phase":
        pass  # the phase is already back to active
    conn.commit()
    _publish(bus, "reversed", new)
    return new


def take_over(conn, bus, project_id: str, approval_id: str, *, decider_id: str) -> dict:
    """A human takes an open lead-mode approval; from now on only a human can decide it."""
    a = get(conn, project_id, approval_id)
    _check_open(conn, bus, a)
    if a["mode"] != "lead":
        raise GateError(409, "NOT_LEAD_MODE", f"approval {approval_id} is not waiting for the lead agent")
    if not _update_if(conn, project_id, approval_id, {"status": "open", "mode": "lead"}, mode="human"):
        raise _too_late(approval_id)
    audit.record(conn, project_id, "took over approval", "approval", approval_id, {},
                 actor_type="human", actor_id=decider_id)
    conn.commit()
    new = get(conn, project_id, approval_id)
    _publish(bus, "taken_over", new)
    return new


def escalate(conn, bus, project_id: str, approval_id: str, *, decider_id: str, note: str,
             for_person: str | None = None, plain: dict | None = None) -> dict:
    """The lead agent declines to decide. In autonomous mode the task is parked as stuck. `for_person` is moshpit's
    own reason that only the human may decide it from now on. `plain` is the question written again for the person who
    reads it; it is stored beside the agent's own text, which is never changed (repeats, late answers and decision
    records match on that text)."""
    a = get(conn, project_id, approval_id)
    _check_open(conn, bus, a)
    _check_lead(conn, a, decider_id)
    if not (note or "").strip():
        raise GateError(422, "NOTE_REQUIRED", "an escalation needs the lead's recommendation")
    if a["gate"] == "proposal":  # once the lead passed it on, a change of the mode does not give it back
        for_person = for_person or "the lead passed it on"
    add = {**a["payload"]}
    if for_person:
        add.update(for_person=True, human_reason=for_person)
    if plain is not None:
        add["plain"] = plain
    if not _update_if(conn, project_id, approval_id, {"status": "open", "mode": "lead"}, mode="human", escalated=1,
                      decision_note=note,
                      **({"payload": db.dumps(add)} if add != a["payload"] else {})):
        raise _too_late(approval_id)
    audit.record(conn, project_id, "escalated approval", "approval", approval_id,
                 {"note": note, **({"reason": for_person} if for_person else {})},
                 actor_type="agent", actor_id=decider_id)
    _, autonomy = load_policy(conn, project_id)
    parked = None
    if autonomy == "autonomous" and a["task_id"]:
        t = tasks.get(conn, project_id, a["task_id"])
        if t["status"] in ("building", "review"):
            parked = tasks.apply_transition(conn, project_id, a["task_id"], "stuck", actor_type="agent",
                                            actor_id=decider_id, note=f"escalated {approval_id}", via="gate")
            audit.record(conn, project_id, "parked task", "task", a["task_id"], {"approval": approval_id},
                         actor_type="agent", actor_id=decider_id)
    conn.commit()
    new = get(conn, project_id, approval_id)
    _publish(bus, "escalated", new)
    if parked:
        tasks.publish_task(bus, project_id, parked)
    return new


def escalate_unanswered(conn, bus, project_id: str, approval_id: str, reason: str) -> dict | None:
    """The lead has not answered this question within the project's timeout: it goes to the human.

    The same row keeps its number, its text and its `open` status, so the question is not duplicated and the asker
    keeps waiting on it; only the mode changes, and a late lead answer is then refused (`_check_lead` says why).
    The write is conditional on the row still being the lead's open question, so an answer, an escalation or a
    take-over that landed between the read and the write wins and nothing is written: a question is never handled
    twice. Returns the row, or None when it was left alone. This function owns the transaction: it commits on
    success and rolls back when there was nothing to write."""
    a = get(conn, project_id, approval_id)
    if a["gate"] == "proposal":  # the page says who did not answer
        reason = reason.replace("the lead did", "the lead agent did").replace(" min", " minutes")
    payload = {**_payload(a), "human_reason": reason}  # only moshpit says why the human is needed
    cur = conn.execute("UPDATE approval SET mode = 'human', escalated = 1, payload = ?"
                       " WHERE project_id = ? AND id = ? AND status = 'open' AND mode = 'lead' AND escalated = 0",
                       (db.dumps(payload), project_id, approval_id))
    if cur.rowcount != 1:  # decided, escalated or taken over in the same instant
        conn.rollback()
        return None
    audit.record(conn, project_id, "escalated approval", "approval", approval_id, {"reason": reason},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    new = get(conn, project_id, approval_id)
    _publish(bus, "escalated", new)
    return new


def expire_due(conn, bus, project_id: str) -> list[str]:
    """Expire open approvals past `expires_at`. The waiting agent gets a refusal."""
    rows = conn.execute("SELECT id FROM approval WHERE project_id = ? AND status = 'open'"
                        " AND expires_at IS NOT NULL AND expires_at <= ?", (project_id, db.now())).fetchall()
    ids = []
    for aid in [r["id"] for r in rows]:
        if not _update_if(conn, project_id, aid, {"status": "open"}, status="expired", decided_at=db.now(), decided_by="moshpit"):
            continue
        ids.append(aid)
        audit.record(conn, project_id, "expired approval", "approval", aid, {},
                     actor_type="moshpit", actor_id="moshpit")
        _side_effects_rejected(conn, bus, get(conn, project_id, aid), "moshpit", "moshpit")
    conn.commit()
    for aid in ids:
        _publish(bus, "expired", get(conn, project_id, aid))
    return ids


# ---- waiting ----

async def wait_for_decision(bus, connect: Callable[[], sqlite3.Connection], project_id: str,
                            approval_id: str, timeout: float | None = None) -> dict:
    """Wait until the approval is no longer open and return it (status approved, rejected, answered or
    expired). Raises asyncio.TimeoutError after `timeout` seconds. `connect` returns a new connection.
    Workers call this from the permission callback."""
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    q = bus.subscribe()  # subscribe first, then read, so no event is missed

    def read() -> dict:
        conn = connect()
        try:
            a = get(conn, project_id, approval_id)
            if a["status"] == "open" and a["expires_at"] and a["expires_at"] <= db.now():
                expire_due(conn, bus, project_id)
                a = get(conn, project_id, approval_id)
            return a
        finally:
            conn.close()

    try:
        a = read()
        while a["status"] == "open":
            wait = None if deadline is None else deadline - loop.time()
            if wait is not None and wait <= 0:
                raise TimeoutError()
            if a["expires_at"]:
                left = (datetime.fromisoformat(a["expires_at"]) - datetime.now(UTC)).total_seconds()
                wait = left + 0.05 if wait is None else min(wait, left + 0.05)
            try:
                await asyncio.wait_for(q.get(), timeout=max(wait, 0) if wait is not None else None)
            except TimeoutError:
                if deadline is not None and loop.time() >= deadline:
                    raise
            a = read()
        return a
    finally:
        bus.unsubscribe(q)
