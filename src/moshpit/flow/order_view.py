"""The order page's data: the open tasks top first, each with its state and why it cannot start yet."""

import json
import sqlite3

from moshpit.flow import order, order_move

STATES = {"building": "being built", "review": "review", "stuck": "stuck", "ready": "ready"}  # any other: waiting


def _stuck_note(c: sqlite3.Connection, pid: str, tid: str) -> str:
    for r in c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                       " AND action = 'changed task status' ORDER BY id DESC", (pid, tid)):
        detail = json.loads(r["detail"] or "{}")
        if detail.get("to") == "stuck":
            return detail.get("note") or ""
    return ""


def build(c: sqlite3.Connection, pid: str, lanes: dict[str, str], reasons: dict[str, str]) -> dict:
    """`lanes`: milestone id -> now, next, later or done, as the roadmap page names them. `reasons`: ready task id ->
    why the dispatcher does not start it."""
    ids = order.open_order(c, pid)
    direct, reach = order_move.waits(c, pid, ids)
    rows = {r["id"]: r for r in c.execute(
        "SELECT t.id, t.title, t.status, i.title AS functionality, m.id AS mid, m.name AS milestone FROM task t"
        " LEFT JOIN roadmap_item i ON i.project_id = t.project_id AND i.id = t.item_id LEFT JOIN milestone m"
        " ON m.project_id = i.project_id AND m.id = i.milestone_id WHERE t.project_id = ?", (pid,))}
    asked: set[str] = set()  # a changed spec has one gate that holds several tasks; its task_id is the first only
    for r in c.execute("SELECT task_id, payload FROM approval WHERE project_id = ? AND gate = 'spec'"
                       " AND status = 'open'", (pid,)):
        asked.update([r["task_id"], *(json.loads(r["payload"] or "{}").get("held_tasks") or [])])
    out = []
    for place, tid in enumerate(ids, 1):
        row = rows[tid]
        state, running = STATES.get(row["status"], "waiting"), row["status"] in ("building", "review")
        blockers = [t for t in ids if t in direct[tid]]
        why = ""
        if row["status"] == "stuck":
            why = _stuck_note(c, pid, tid)
        elif not running:
            if tid in reach[tid]:
                state, why = "waiting", "in a loop, cannot start"
            elif row["status"] == "spec" and tid in asked:
                why = "its spec waits for approval"
            elif blockers:
                state, why = "waiting", f"waits for {', '.join(blockers)}"
            elif row["status"] == "ready":
                why = reasons.get(tid) or ""
            else:
                why = "not ready yet"
        out.append({"id": tid, "title": row["title"], "place": place, "functionality": row["functionality"] or "",
                    "milestone": row["milestone"] or "", "lane": lanes.get(row["mid"], ""), "state": state,
                    "why": why, "running": running})
    version = c.execute("SELECT order_version FROM project WHERE id = ?", (pid,)).fetchone()[0]
    return {"version": version, "tasks": out}
