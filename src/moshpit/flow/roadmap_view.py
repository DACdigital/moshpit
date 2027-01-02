"""The roadmap as the PO reads it: phases in order (Now, Next, Later), priority inside each, what waits for what.

Read-only. Built from `plan.get_roadmap` plus acceptance results. Progress counts task state and passed
scenarios only; the view has no hours and no dates.
"""

import asyncio
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import yaml
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from moshpit.flow import merge_hold
from moshpit import audit
from moshpit.flow import acceptance, discovery, future, go_ahead, order_move, order_view, plan, po, roadmap_draft
from moshpit.flow.gitio import REPO_LOCK, commit_paths, git, snapshot
from moshpit.flow.gitio import head as commit_head
from moshpit.flow.routes import Conn, _proj
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, unlink_under, write_bytes_under

log = logging.getLogger(__name__)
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
            out.append({"kind": "question", "ref": a["id"], "task": a["task_id"], "text": "a blocking question is open"})
    return out


def _criteria(conn: sqlite3.Connection, pid: str, item: dict, scenarios: list[dict]) -> list[dict]:
    """The numbered criteria of the item's spec, each with the latest results of the scenarios that cover it."""
    row = conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ?", (pid, item["id"])).fetchone()
    out = []
    for n, text in plan.criteria_texts(row["body"] if row else "").items():
        found = [s["status"] for s in scenarios if n in s["covers"]]
        out.append({"n": n, "name": item["criteria_names"].get(str(n)), "text": text,
                    "scenarios": {"pass": found.count("pass"), "fail": found.count("fail"),
                                  "not_run": found.count("not-run")}})
    return out


def _times(conn: sqlite3.Connection, pid: str) -> dict[str, dict[str, str]]:
    """Task -> when it was first built and when it was last done, from the audit log. A task from before the log
    has neither."""
    out: dict[str, dict[str, str]] = {}
    for r in conn.execute("SELECT object_id, ts, detail FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                          " AND action = 'changed task status' ORDER BY ts, rowid", (pid,)):
        to = json.loads(r["detail"] or "{}").get("to")
        if to == "building":
            out.setdefault(r["object_id"], {}).setdefault("started_at", r["ts"])
        elif to == "done":
            out.setdefault(r["object_id"], {})["ended_at"] = r["ts"]
    return out


def _tasks(conn: sqlite3.Connection, pid: str, live: list[dict], times: dict[str, dict[str, str]]) -> list[dict]:
    """The tasks in plan order, each with the earlier tasks of the item it waits for because they own the same files.
    Only direct waits: one that another wait already implies is left out."""
    owns = {r["id"]: json.loads(r["owns"] or "[]")
            for r in conn.execute("SELECT id, owns FROM task WHERE project_id = ?", (pid,))}
    before: dict[str, set[str]] = {}  # task -> everything it waits for, followed to the end
    out, held = [], merge_hold.held(conn, pid)
    for t in live:
        waits = [e for e in before if plan.overlaps(owns[t["id"]], owns[e])]
        before[t["id"]] = set(waits).union(*(before[e] for e in waits))
        implied = set().union(*(before[e] for e in waits))
        out.append({"id": t["id"], "title": t["title"], "status": t["status"], "covers": t["covers"],
                    "waits_for": [e for e in waits if e not in implied] + ([held[t["id"]]] if t["id"] in held else []),
                    "started_at": times.get(t["id"], {}).get("started_at"),
                    "ended_at": times.get(t["id"], {}).get("ended_at") if t["status"] == "done" else None})
    return out


def _item(conn, data_dir: Path | str, pid: str, it: dict, priority: int, looped: set[str], times: dict) -> dict:
    accepted = acceptance.item_view(conn, data_dir, pid, it["id"])
    sc = accepted["totals"]
    live = [t for t in it["tasks"] if t["status"] != "cancelled"]
    return {"id": it["id"], "title": it["title"], "priority": priority, "status": it["status"],
            "criteria": _criteria(conn, pid, it, accepted["scenarios"]), "tasks": _tasks(conn, pid, live, times),
            "in_loop": it["id"] in looped and bool(it["held_by"]),
            "after": it["after"], "human_step": it["human_done"], "blocked_by": _blockers(conn, pid, it),
            "tasks_done": sum(t["status"] == "done" for t in live), "tasks_total": len(live),
            "scenarios": {"pass": sc["pass"], "fail": sc["fail"], "not_run": sc["not_run"]}}


def build(conn: sqlite3.Connection, data_dir: Path | str, pid: str) -> dict:
    phases, open_n = [], 0
    milestones = plan.get_roadmap(conn, pid)["milestones"]
    looped = plan.waits_in_a_loop(milestones)
    ticked = go_ahead.given(conn, pid)
    times = _times(conn, pid)
    for position, m in enumerate(milestones, 1):
        items = [_item(conn, data_dir, pid, it, n, looped, times) for n, it in enumerate(m["items"], 1)]
        done_n = sum(i["tasks_done"] + i["scenarios"]["pass"] for i in items)
        total_n = sum(i["tasks_total"] + sum(i["scenarios"].values()) for i in items)
        kept = "goal" in m and not items  # kept for later: it takes no place in Now, Next, Later
        if m["status"] == "done":
            lane = "done"
        elif kept:
            lane = "later"
        else:
            lane = LANES[min(open_n, len(LANES) - 1)]
            open_n += 1
        unmet = [i for i in m["after"] if not plan.item_done(conn, pid, i)]
        phases.append({
            "id": m["id"], "name": m["name"], "position": position, "lane": lane, "after": m["after"],
            "future": kept, "goal": m.get("goal"), "features": m.get("features", []), "go_ahead": m["id"] in ticked,
            "blocked_by": [{"kind": "item", "ref": i, "text": f"after {i}"} for i in unmet], "items": items,
            "progress": {"tasks_done": sum(i["tasks_done"] for i in items),
                         "tasks_total": sum(i["tasks_total"] for i in items),
                         "scenarios_pass": sum(i["scenarios"]["pass"] for i in items),
                         "scenarios_total": sum(sum(i["scenarios"].values()) for i in items),
                         "pct": round(100 * done_n / total_n) if total_n else 0}})
    return {"phases": phases}


# The draft: the architect's "First roadmap" section, shown while the planner has no roadmap. The text is agent
# text, so it leaves here as blocks of plain text (heading, bullet, paragraph), never as markup, and is capped.
DRAFT_MAX_BYTES = 64 * 1024
DRAFT_MAX_BLOCKS = 200
DRAFT_MAX_LINE = 2000


def draft_blocks(text: str) -> list[dict]:
    """Split Markdown-ish text into plain-text blocks. Nothing is interpreted: tags and links stay as typed."""
    blocks: list[dict] = []
    para: list[str] = []

    def add(kind: str, line: str) -> None:
        if len(blocks) < DRAFT_MAX_BLOCKS:
            blocks.append({"kind": kind, "text": line[:DRAFT_MAX_LINE]})

    def flush() -> None:
        if para:
            add("paragraph", " ".join(para))
            para.clear()

    for raw in text.splitlines():
        line = raw.strip()
        heading = re.match(r"^#{1,6}\s+(.+)$", line)
        bullet = re.match(r"^[-*]\s+(.+)$", line)
        if heading or bullet:
            flush()
            add("heading" if heading else "bullet", (heading or bullet).group(1).strip())  # type: ignore[union-attr]
        elif line:
            para.append(line)
        else:
            flush()
    flush()
    return blocks


def draft(repo: Path | str) -> dict | None:
    """The discovery roadmap as {"blocks": [...]}, or None when there is none or it cannot be read safely."""
    try:
        text = discovery.read_sections(repo, "architecture", max_bytes=DRAFT_MAX_BYTES).get("roadmap", "")
    except (OSError, ValueError):  # missing, a link, not a regular file, too big, not UTF-8
        return None
    blocks = draft_blocks(text)
    return {"blocks": blocks} if blocks else None


@router.get("/roadmap/view")
def roadmap_view(pid: str, request: Request, c: sqlite3.Connection = Conn):
    project = _proj(request, c, pid)
    view = build(c, request.app.state.runs.data_dir, pid)
    # the "Where next?" button: only a project that came in with its code has that page to go to
    if view["phases"]:
        return {**view, "acceptance_on": acceptance.settings(project)["on"], "came_with_code":
                future.came_with_code(c, project["repo_path"]), "draft": None, "draft_structured": None}
    return {**view, "came_with_code": future.came_with_code(c, project["repo_path"]), "draft":
            draft(project["repo_path"]), "draft_structured": roadmap_draft.read(project)}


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


def _yaml_text(repo: Path, kind: str, new_order: list[str], mid: str | None) -> str:
    try:
        doc = yaml.safe_load(plan.read_roadmap(repo) or "")
        milestones = doc["milestones"]
    except (ValueError, KeyError, TypeError, yaml.YAMLError):
        raise GateError(409, "ROADMAP_FILE_UNREADABLE", plan.ROADMAP_UNREADABLE)
    rank = {i: n for n, i in enumerate(new_order)}
    if kind == "milestone":
        doc["milestones"] = sorted(milestones, key=lambda m: rank.get(m.get("id"), len(rank)))
    else:
        for m in milestones:
            if m.get("id") == mid:
                m["items"] = sorted(m.get("items") or [], key=lambda i: rank.get(i.get("id"), len(rank)))
    return plan.roadmap_text(doc)


def _warnings(conn: sqlite3.Connection, pid: str, kind: str, target: str) -> list[str]:
    """Dependencies the new order contradicts and that involve the moved thing. A warning, never a block."""
    ms = plan.get_roadmap(conn, pid)["milestones"]
    key: dict[str, tuple[int, int]] = {}  # item -> (phase rank, item rank)
    owner: dict[str, str] = {}
    for mn, m in enumerate(ms):
        for n, it in enumerate(m["items"]):
            key[it["id"]], owner[it["id"]] = (mn, n), m["id"]
    out = []
    for mn, m in enumerate(ms):
        for dep in m["after"]:
            if dep in key and key[dep][0] > mn and (target in (m["id"], owner[dep]) if kind == "milestone" else False):
                out.append(f"{m['id']} waits for {dep}, but {dep} is now in a later phase ({owner[dep]}).")
        for it in m["items"]:
            for dep in it["after"]:
                if dep in key and key[dep] > key[it["id"]] and (
                        target in (it["id"], dep) if kind == "item" else target in (m["id"], owner[dep])):
                    out.append(f"{it['id']} waits for {dep}, but {dep} is now later in the order.")
    return out


def _commit_db(conn: sqlite3.Connection) -> None:
    conn.commit()


def _restore(repo: Path, rels: list[str], saved: dict[Path, bytes | None], commit: str | None) -> bool:
    """Put the files and git back as they were before the move: no commit of ours, no staged leftovers.
    Every step is tried even if an earlier one failed. Returns False if any step failed (logged)."""
    ok = True

    def step(what: str, fn) -> None:
        nonlocal ok
        try:
            fn()
        except Exception:
            ok = False
            log.exception("roadmap reorder undo step failed: %s", what)

    if commit:
        def drop_commit() -> None:
            if commit_head(repo) == commit:
                git(repo, "reset", "-q", "--soft", "HEAD~1", check=False)
        step("drop commit", drop_commit)
    step("unstage", lambda: git(repo, "reset", "-q", "--", *rels, check=False))
    for f, old in saved.items():
        step(f"restore {f.name}", lambda f=f, old=old: _put_back(repo, f.relative_to(repo).as_posix(), old))
    return ok


def _put_back(repo: Path, rel: str, old: bytes | None) -> None:
    """One file back to `old` (removed when there was none). No link below the repo is followed."""
    try:
        if snapshot(repo, rel) == old:
            return  # never changed: a write here could only fail for the reason the move failed
    except ReadError:
        pass  # a link or the like: the write replaces a link at the name and refuses a linked folder
    *parts, name = rel.split("/")
    if old is None:
        unlink_under(repo, parts, name)
    else:
        write_bytes_under(repo, parts, name, old)


def reorder(conn: sqlite3.Connection, project: dict, body: Reorder, *, actor_id: str) -> dict:
    """The PO moves a phase, or an item inside its phase. The file, the database and a decision change together or
    not at all. HTTP only: not an MCP tool, so an agent can propose a move but never apply it.

    Call it with the project lock held (`put_order` does). Order of work: the steps that can be undone first
    (roadmap.yaml, database rows in an open transaction, decisions.md written but not committed), then one git
    commit of both files, then the database commit. A failure anywhere restores the files, drops the commit if one
    was made and rolls the database back. The audit row comes last and is best effort."""
    pid, repo = project["id"], Path(project["repo_path"])
    # Same lock order as set_after and write_plan: the database write lock first, then REPO_LOCK.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        table, ids, mid = _siblings(conn, pid, body.kind, body.id)
        reason = body.reason.strip()
        if not reason:
            raise GateError(422, "REASON_REQUIRED", "say why: the reason is recorded as a decision")
        if body.position > len(ids):
            raise GateError(422, "BAD_POSITION", f"position is 1 to {len(ids)}")
        new = [i for i in ids if i != body.id]
        new.insert(body.position - 1, body.id)
        if new == ids:
            raise GateError(409, "NO_CHANGE", f"{body.id} is already at position {body.position}; nothing was recorded")
    except BaseException:
        conn.rollback()
        raise
    rels = [".moshpit/roadmap.yaml", po.FILE]
    with REPO_LOCK:
        saved: dict[Path, bytes | None] = {}
        commit: str | None = None
        try:
            text = _yaml_text(repo, body.kind, new, mid)  # read inside the lock: no change lands between read and write
            try:
                saved = {repo / rel: snapshot(repo, rel) for rel in rels}  # a linked file is refused, never copied
                write_bytes_under(repo, (".moshpit",), "roadmap.yaml", text.encode())
            except ReadError as e:
                raise plan.refused("roadmap.yaml", e, "ROADMAP_WRITE_FAILED") from None
            except OSError:
                raise GateError(500, "ROADMAP_WRITE_FAILED", "roadmap.yaml could not be written, so the order was not changed")
            for n, i in enumerate(new, 1):
                where = "id = ?" if body.kind == "milestone" else "id = ? AND milestone_id = ?"
                conn.execute(f"UPDATE {table} SET position = ? WHERE project_id = ? AND {where}",
                             (n, pid, i, *([mid] if mid else [])))
            warnings = _warnings(conn, pid, body.kind, body.id)
            where_txt = f"{body.id} to position {body.position}" + (f" of {mid}" if mid else "")
            d = po.add(conn, project, f"Move {body.kind} {where_txt}?", f"Moved. The order is now: {', '.join(new)}.",
                       kind="reorder", by="human", context=reason, asked_by="PO", commit=False)
            commit = commit_paths(repo, rels, f"Reorder roadmap ({d['id']})")
            _commit_db(conn)
        except BaseException as e:
            conn.rollback()
            restored = _restore(repo, rels, saved, commit)
            if not isinstance(e, Exception) or (isinstance(e, GateError) and restored):
                raise
            if not isinstance(e, GateError):
                log.exception("roadmap reorder failed")
            if restored:
                raise GateError(500, "REORDER_FAILED", "the order was not changed")
            raise GateError(500, "REORDER_FAILED", "the order was not changed, but undoing the move failed too: "
                            "roadmap.yaml, decisions.md and git state may need manual repair")
    try:  # last and best effort: the move is done, a missing audit row must not undo it or fail the request
        audit.record(conn, pid, "reordered roadmap", body.kind, body.id,
                     {"position": body.position, "order": new, "decision": d["id"], "commit": commit},
                     actor_type="human", actor_id=actor_id)
        _commit_db(conn)
    except Exception:
        conn.rollback()
        log.warning("roadmap reorder %s done, but the audit row could not be written", d["id"], exc_info=True)
    return {"kind": body.kind, "id": body.id, "order": new, "decision": d["id"], "commit": commit, "warnings": warnings}


# One move at a time per project: two clicks at once must not interleave file, database and git.
_locks: dict[str, list] = {}  # project -> [lock, users]; removed when the last user leaves


@asynccontextmanager
async def _project_lock(pid: str):
    entry = _locks.setdefault(pid, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _locks.pop(pid, None)


class Move(BaseModel):
    task: str = Field(min_length=1, max_length=100)
    before: str | None = Field(default=None, max_length=100)  # None: to the end
    version: int = Field(ge=0)  # of the order this move was made from
    both: bool = False  # take along what waits for it, or what it waits for
    reason: str = Field(default="", max_length=2000)


@router.post("/roadmap/order/move")
async def post_move(pid: str, body: Move, request: Request, c: sqlite3.Connection = Conn):
    """A person moves a task in the one order (flow.order_move)."""
    await run_in_threadpool(_proj, request, c, pid)
    async with _project_lock(pid):
        out = await run_in_threadpool(order_move.move, c, pid, body.task, body.before, version=body.version,
                                      both=body.both, reason=body.reason, actor_id=request.app.state.actor)
    request.app.state.bus.publish({"kind": "roadmap", "project_id": pid})  # other open pages load the new order
    return out


@router.get("/roadmap/order")
async def get_order(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """The order page: the open tasks top first (flow.order_view) and the version a move has to name."""
    await run_in_threadpool(_proj, request, c, pid)
    dispatcher = request.app.state.flow.dispatcher
    await dispatcher._refresh_health(pid)  # a local endpoint is checked in a thread, not on the loop

    def read() -> dict:
        lanes = {p["id"]: p["lane"] for p in build(c, request.app.state.runs.data_dir, pid)["phases"]}
        reasons = {r["task_id"]: r["reason"] for r in dispatcher.evaluate(c, pid)}
        return order_view.build(c, pid, lanes, reasons)

    return await run_in_threadpool(read)


@router.put("/roadmap/order")
async def put_order(pid: str, body: Reorder, request: Request, c: sqlite3.Connection = Conn):
    """The PO reorders phases or the items of a phase. Each move is recorded as a decision (D-number).
    The response has `warnings` for a move that contradicts an `after` dependency; it is allowed."""
    project = await run_in_threadpool(_proj, request, c, pid)
    async with _project_lock(pid):
        return await run_in_threadpool(reorder, c, project, body, actor_id=request.app.state.actor)
