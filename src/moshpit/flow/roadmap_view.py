"""The roadmap as the PO reads it: phases in order (Now, Next, Later), priority inside each, what waits for what.

Read-only. Built from `plan.get_roadmap` plus acceptance results. Progress counts task state and passed
scenarios only; the view has no hours and no dates.
"""

import json
import os
import sqlite3
from pathlib import Path
from typing import Literal

import yaml
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from moshpit import audit
from moshpit.flow import acceptance, plan, po
from moshpit.flow.gitio import commit_paths
from moshpit.flow.routes import Conn, _proj
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_data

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


# Reorder -------------------------------------------------------------------------------

class Reorder(BaseModel):
    kind: Literal["milestone", "item"]
    id: str = Field(min_length=1, max_length=100)
    position: int = Field(ge=1, le=1000)  # 1 = first
    reason: str = Field(min_length=1, max_length=2000)


def _siblings(conn: sqlite3.Connection, pid: str, kind: str, target: str) -> tuple[str, list[str], str | None]:
    """(table, sibling ids in order, milestone id of an item). Raises 404 for an unknown target."""
    if kind == "milestone":
        rows = conn.execute("SELECT id FROM milestone WHERE project_id = ? ORDER BY position", (pid,)).fetchall()
        ids = [r["id"] for r in rows]
        mid = None
    else:
        row = conn.execute("SELECT milestone_id FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, target)).fetchone()
        mid = row["milestone_id"] if row else None
        rows = conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? AND milestone_id = ? ORDER BY position",
                            (pid, mid)).fetchall()
        ids = [r["id"] for r in rows]
    if target not in ids:
        raise GateError(404, "NOT_FOUND", f"no {kind} {target}")
    return ("milestone" if kind == "milestone" else "roadmap_item"), ids, mid


def _yaml_text(path: Path, kind: str, new_order: list[str], mid: str | None) -> str:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        milestones = doc["milestones"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        raise GateError(409, "ROADMAP_FILE_UNREADABLE",
                        "roadmap.yaml cannot be read, so the order was not changed. Ask the planner to write the plan again.")
    rank = {i: n for n, i in enumerate(new_order)}
    if kind == "milestone":
        doc["milestones"] = sorted(milestones, key=lambda m: rank.get(m.get("id"), len(rank)))
    else:
        for m in milestones:
            if m.get("id") == mid:
                m["items"] = sorted(m.get("items") or [], key=lambda i: rank.get(i.get("id"), len(rank)))
    return yaml.safe_dump(scrub_data(doc), sort_keys=False)


def reorder(conn: sqlite3.Connection, project: dict, body: Reorder, *, actor_id: str) -> dict:
    """The PO moves a phase, or an item inside its phase. The file, the database and a decision change together or
    not at all. HTTP only: not an MCP tool, so an agent can propose a move but never apply it."""
    pid, repo = project["id"], Path(project["repo_path"])
    table, ids, mid = _siblings(conn, pid, body.kind, body.id)
    reason = body.reason.strip()
    if not reason:
        raise GateError(422, "REASON_REQUIRED", "say why: the reason is recorded as a decision")
    if body.position > len(ids):
        raise GateError(422, "BAD_POSITION", f"position is 1 to {len(ids)}")
    new = [i for i in ids if i != body.id]
    new.insert(body.position - 1, body.id)
    if new == ids:
        raise GateError(409, "NO_CHANGE", f"{body.id} is already at position {body.position}")
    path = repo / ".moshpit" / "roadmap.yaml"
    text = _yaml_text(path, body.kind, new, mid)
    old_text = path.read_text(encoding="utf-8")
    tmp = path.with_name("roadmap.yaml.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise GateError(500, "ROADMAP_WRITE_FAILED", "roadmap.yaml could not be written, so the order was not changed")
    try:
        for n, i in enumerate(new, 1):
            where = "id = ?" if body.kind == "milestone" else "id = ? AND milestone_id = ?"
            conn.execute(f"UPDATE {table} SET position = ? WHERE project_id = ? AND {where}",
                         (n, pid, i, *([mid] if mid else [])))
        where_txt = f"{body.id} to position {body.position}" + (f" of {mid}" if mid else "")
        d = po.add(conn, project, f"Move {body.kind} {where_txt}?", f"Moved. The order is now: {', '.join(new)}.",
                   kind="reorder", by="human", context=reason, asked_by="PO")
        commit = commit_paths(repo, [".moshpit/roadmap.yaml"], f"Reorder roadmap ({d['id']})")
        audit.record(conn, pid, "reordered roadmap", body.kind, body.id,
                     {"position": body.position, "order": new, "decision": d["id"], "commit": commit},
                     actor_type="human", actor_id=actor_id)
        conn.commit()
    except Exception:
        conn.rollback()
        path.write_text(old_text, encoding="utf-8")  # the file goes back with the database
        raise
    return {"kind": body.kind, "id": body.id, "order": new, "decision": d["id"], "commit": commit}


@router.put("/roadmap/order")
def put_order(pid: str, body: Reorder, request: Request, c: sqlite3.Connection = Conn):
    """The PO reorders phases or the items of a phase. Each move is recorded as a decision (D-number)."""
    return reorder(c, _proj(request, c, pid), body, actor_id=request.app.state.actor)
