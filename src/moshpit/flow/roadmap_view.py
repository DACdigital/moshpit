"""The roadmap as the PO reads it: phases in order (Now, Next, Later), priority inside each, what waits for what.

Read-only. Built from `plan.get_roadmap` plus acceptance results. Progress counts task state and passed
scenarios only; the view has no hours and no dates.
"""

import json
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Request

from moshpit import db
from moshpit.flow import acceptance, plan
from moshpit.flow.routes import Conn, _proj

router = APIRouter(prefix="/v1/projects/{pid}")

LANES = ("now", "next", "later")


def _blockers(conn: sqlite3.Connection, pid: str, item: dict) -> list[dict]:
    """Why this item cannot move: items it waits for, a human step, a stuck task, a blocking question."""
    out = [{"kind": "item", "ref": ref, "text": f"after {ref}"} for ref in item["held_by"]]
    if item["status"] == "waits_for_human":
        out.append({"kind": "human", "ref": item["id"], "text": "waits for you to mark it done"})
    for t in item["tasks"]:
        if t["status"] == "stuck":
            out.append({"kind": "stuck", "ref": t["id"], "text": f"{t['id']} is stuck"})
    ids = {t["id"] for t in item["tasks"]}
    for a in conn.execute("SELECT id, task_id, payload FROM approval WHERE project_id = ? AND gate = 'question'"
                          " AND status = 'open'", (pid,)):
        if a["task_id"] in ids and json.loads(a["payload"] or "{}").get("blocking"):
            out.append({"kind": "question", "ref": a["id"], "text": "a blocking question is open"})
    return out


def _item(conn, data_dir: Path | str, pid: str, it: dict, priority: int) -> dict:
    sc = acceptance.item_view(conn, data_dir, pid, it["id"])["totals"]
    live = [t for t in it["tasks"] if t["status"] != "cancelled"]
    return {"id": it["id"], "title": it["title"], "priority": priority, "status": it["status"],
            "after": it["after"], "human_step": it["human_done"], "blocked_by": _blockers(conn, pid, it),
            "tasks_done": sum(t["status"] == "done" for t in live), "tasks_total": len(live),
            "scenarios": {"pass": sc["pass"], "fail": sc["fail"], "not_run": sc["not_run"]}}


def build(conn: sqlite3.Connection, data_dir: Path | str, pid: str) -> dict:
    phases, open_n = [], 0
    for position, m in enumerate(plan.get_roadmap(conn, pid)["milestones"], 1):
        items = [_item(conn, data_dir, pid, it, n) for n, it in enumerate(m["items"], 1)]
        done_n = sum(i["tasks_done"] + i["scenarios"]["pass"] for i in items)
        total_n = sum(i["tasks_total"] + sum(i["scenarios"].values()) for i in items)
        if m["status"] == "done":
            lane = "done"
        else:
            lane = LANES[min(open_n, len(LANES) - 1)]
            open_n += 1
        unmet = [i for i in m["after"] if not plan.item_done(conn, pid, i)]
        phases.append({
            "id": m["id"], "name": m["name"], "position": position, "lane": lane, "after": m["after"],
            "blocked_by": [{"kind": "item", "ref": i, "text": f"after {i}"} for i in unmet], "items": items,
            "progress": {"tasks_done": sum(i["tasks_done"] for i in items),
                         "tasks_total": sum(i["tasks_total"] for i in items),
                         "scenarios_pass": sum(i["scenarios"]["pass"] for i in items),
                         "scenarios_total": sum(sum(i["scenarios"].values()) for i in items),
                         "pct": round(100 * done_n / total_n) if total_n else 0}})
    return {"phases": phases}


@router.get("/roadmap/view")
def roadmap_view(pid: str, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    return build(c, request.app.state.runs.data_dir, pid)
