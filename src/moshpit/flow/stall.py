"""Stalled tasks and blocking draft specs, read from the database and the run state. Pure reads.

The invariant: a task in building, or in review with no review of this round and no approval that counts, that has no live or queued run, no queued
start, no open gate and no flow step in flight is stalled. So is one that a rejected merge or a review sends back and that
is still in review. The Your move card, the Stalled panel and the stalled pass
all read `find`, so they cannot disagree.
"""

import json
import sqlite3

from moshpit.flow import merge_hold
from moshpit.flow import plan, plan_scope, reviewed


RESTARTED = "restarted stalled task"  # the audit action of the one restart a stalled task gets
SEND_BACK = "send_back"  # the kind of a stalled task whose move back to its builder is still to be made
STALLED_AGAIN = "STALLED_AGAIN"  # the code of the failed-step notice when the restart did not help


def covered(c: sqlite3.Connection, pid: str, mgr, flow) -> set[str]:
    """Task ids that something works on or waits for: a live, queued or launching run, a queued start, a gate, tests or a
    merge check running, or a flow step in flight."""
    ids: set[str] = set()
    if mgr is not None:
        ids |= mgr.active_task_ids(pid)
    if flow is not None:
        ids |= {t for (p, t) in dict(getattr(flow, "checking", None) or {}) if p == pid}
        ids |= {t for (p, t) in dict(getattr(flow, "inflight", None) or {}) if p == pid}
    ids |= {r["task_id"] for r in c.execute("SELECT task_id FROM start_queue WHERE project_id = ?", (pid,))}
    ids |= {r[0] for r in c.execute("SELECT task_id FROM approval WHERE project_id = ? AND status = 'open' AND task_id IS NOT NULL",
                                    (pid,))}
    return ids | set(merge_hold.held(c, pid))


def restarts_in_phase(c: sqlite3.Connection, pid: str, tid: str, status: str) -> int:
    """How many times the stalled pass restarted the task since it last moved into `status`. An older restart belongs
    to an earlier phase (a task sent back to building is a new building phase), so it does not count."""
    since = 0
    for r in c.execute("SELECT rowid AS rid, detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND"
                       " object_id = ? AND action = 'changed task status' ORDER BY rowid DESC", (pid, tid)):
        try:
            if json.loads(r["detail"] or "{}").get("to") == status:
                since = r["rid"]
                break
        except ValueError:
            continue
    return c.execute("SELECT COUNT(*) FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ? AND rowid > ?",
                     (pid, tid, RESTARTED, since)).fetchone()[0]


def find(c: sqlite3.Connection, pid: str, cov: set[str], *, review: bool = True) -> list[dict]:
    """Stalled tasks: [{id, title, status, kind, role, agent_id, hint}]. `review` is False when the project reviews by hand
    (auto review off): a task in review then waits for a person on purpose."""
    out = []
    for t in c.execute("SELECT id, title, status, role_id, agent_id, created_at FROM task WHERE project_id = ? AND status IN"
                       " ('building', 'review') ORDER BY rowid", (pid,)):
        if t["id"] in cov:
            continue
        if t["status"] == "building":
            out.append({"id": t["id"], "title": t["title"], "status": "building", "kind": "builder_restart",
                        "role": t["role_id"] or plan.DEFAULT_ROLE, "agent_id": t["agent_id"],
                        "hint": "no builder is running"})
            continue
        if t["agent_id"] and reviewed.send_back_left(c, pid, t["id"]):
            out.append({"id": t["id"], "title": t["title"], "status": "review", "kind": SEND_BACK,
                        "role": t["role_id"] or plan.DEFAULT_ROLE, "agent_id": t["agent_id"],
                        "hint": "it has not gone back to its builder"})
            continue
        if not review:
            continue
        done = reviewed.started_after(c, pid, t["id"], reviewed.into_review(c, pid, t["id"]))
        if not done and not reviewed.approved(c, pid, t["id"]):
            out.append({"id": t["id"], "title": t["title"], "status": "review", "kind": "review", "role": "reviewer",
                        "agent_id": None, "hint": "no review is running"})
    return out


PLANNER_NOTE = "planner_note"  # held_step rows: [project, text] or [project, text, the run that carries it]


ITEM_NOTE = "planner_item_note"  # [project, text, item] waits for the item's build; [.., "taken"]: a planner has it


def noted_items(c: sqlite3.Connection, pid: str, *, waiting: bool = False) -> set[str]:
    """Items with a note that waits for their build to end. Without `waiting`, also the ones whose note a planner has
    and has not finished with: no further task of the item starts until then."""
    rows = [json.loads(r["args"]) for r in c.execute(
        "SELECT args FROM held_step WHERE project_id = ? AND step = ?", (pid, ITEM_NOTE))]
    return {a[2] for a in rows if not (waiting and len(a) > 3)}


def running_items(c: sqlite3.Connection, pid: str) -> set[str]:
    """Items with work being built or reviewed: no plan changes them now."""
    return {r[0] for r in c.execute("SELECT DISTINCT item_id FROM task WHERE project_id = ? AND status IN (?,?)",
                                    (pid, *plan_scope.RUNNING))}


def working(mgr, pid: str) -> set[str]:
    """The agents with a turn in work, an open question or a run that still has to start. A run that stays open after
    its turn without any of these is not at work: nothing comes of it until somebody writes to it."""
    pending = mgr.pending_runs(pid)
    between = {v.agent_id for (p, rid), v in mgr.live.items()
               if p == pid and rid not in pending
               and not (mgr.turn_active(pid, rid) or v.paused or v.outbox or v.po_wait or v.asks)}
    return mgr.busy_agents(pid) - between


def planner_has_specs(c: sqlite3.Connection, pid: str, mgr=None) -> str | None:
    """"running" while a planner works or is queued, "note" while a note waits for one: a draft spec is then the
    planner's to write, not a person's to approve. None otherwise. A note that a run took is left to that run."""
    agents = c.execute("SELECT id, status FROM agent WHERE project_id = ? AND role_id = 'planner'", (pid,)).fetchall()
    if mgr is not None:
        busy = mgr.busy_agents(pid) & {a["id"] for a in agents}
        at_work = bool(busy and busy & working(mgr, pid))
    else:
        at_work = any(a["status"] in ("starting", "running") for a in agents)
    if at_work:
        return "running"
    note = c.execute("SELECT 1 FROM held_step WHERE project_id = ? AND step = ? AND json_array_length(args) = 2",
                     (pid, PLANNER_NOTE)).fetchone()
    return "note" if note else None


def draft_specs(c: sqlite3.Connection, pid: str) -> list[dict]:
    """Draft specs that block tasks and that nothing asks a person to approve: [{item, title, blocked}]. Blocked tasks are
    the item's own tasks that wait for the spec and the tasks of items that wait for the item."""
    asked: set[str] = set()
    for a in c.execute("SELECT task_id, payload FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'open'", (pid,)):
        try:
            item = (json.loads(a["payload"] or "{}")).get("item_id")
        except ValueError:
            item = None
        if item:
            asked.add(item)
        if a["task_id"]:
            row = c.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, a["task_id"])).fetchone()
            if row and row["item_id"]:
                asked.add(row["item_id"])
    waits: dict[str, list[str]] = {}  # item -> the items it waits for
    for r in c.execute("SELECT r.id AS id, r.after_items AS a, m.after_items AS b FROM roadmap_item r LEFT JOIN milestone m"
                       " ON m.project_id = r.project_id AND m.id = r.milestone_id WHERE r.project_id = ?", (pid,)):
        waits[r["id"]] = json.loads(r["a"] or "[]") + json.loads(r["b"] or "[]")
    live = ("backlog", "spec", "ready", "building", "review", "stuck")
    marks = ",".join("?" * len(live))
    out = []
    for s in c.execute("SELECT s.item_id AS item, r.title AS title FROM spec s LEFT JOIN roadmap_item r ON r.project_id = s.project_id"
                       " AND r.id = s.item_id WHERE s.project_id = ? AND s.status = 'draft' ORDER BY s.rowid", (pid,)):
        item = s["item"]
        if item in asked:
            continue
        blocked = {t["id"] for t in c.execute("SELECT id FROM task WHERE project_id = ? AND item_id = ? AND status IN ('backlog', 'spec')",
                                              (pid, item))}
        for other, need in waits.items():
            if item in need and other != item:
                blocked |= {t["id"] for t in c.execute(
                    f"SELECT id FROM task WHERE project_id = ? AND item_id = ? AND status IN ({marks})", (pid, other, *live))}
        if blocked:
            out.append({"item": item, "title": s["title"] or item, "blocked": len(blocked)})
    return out
