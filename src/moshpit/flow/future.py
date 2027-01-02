"""Future milestones: a name, a goal and rough features a person keeps for later. They have no items and no tasks, so
nothing picks them up. Only the page adds, changes and removes them: there is no agent tool."""

import hashlib
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field

from moshpit import audit, db
from moshpit.events import EventBus
from moshpit.flow import plan
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import commit_paths, restoring
from moshpit.gates.errors import GateError


TOLD = "told kept plan"  # object: a kept milestone a planner run is to plan, "" takes that back; detail: the run
ANSWERED = "answered kept plan"  # the answer to a question of such a run: it goes on with the milestones


class Future(BaseModel):
    """What a person writes. Shown as text, and given to agents as data."""
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1, max_length=500)
    features: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=10)


def came_with_code(conn: sqlite3.Connection, repo_path: str) -> bool:
    """The project was added with its code, and its reading was signed or skipped."""
    return conn.execute("SELECT 1 FROM attach WHERE repo_path = ? AND state IN ('skipped','signed')",
                        (repo_path,)).fetchone() is not None


def _entry(mid: str, body: Future) -> dict:
    return {"id": mid, "name": body.name, "goal": body.goal, "features": body.features, "items": []}


def tell(conn: sqlite3.Connection, pid: str, run_id: str, mids: list[str], actor_type: str, actor_id: str) -> None:
    """Record that this planner run is told to plan these kept milestones; [""] takes that back. No commit."""
    for mid in mids:
        audit.record(conn, pid, TOLD, "milestone", mid, {"run_id": run_id}, actor_type=actor_type, actor_id=actor_id)


def told(conn: sqlite3.Connection, pid: str, run_id: str | None) -> list[sqlite3.Row]:
    """(id, name) of the still kept milestones this run, or one it goes on from, was told to plan."""
    rows = conn.execute(
        "WITH RECURSIVE back(id) AS (SELECT ? UNION SELECT COALESCE(r.resumed_from, r.handoff_from) FROM run r"
        " JOIN back ON r.id = back.id WHERE r.project_id = ?) SELECT object_id FROM audit_event WHERE project_id = ?"
        " AND action = ? AND json_extract(detail, '$.run_id') IN (SELECT id FROM back) ORDER BY id",
        (run_id, pid, pid, TOLD)).fetchall()
    mids: list[str] = []
    for r in rows:
        mids = [*mids, r["object_id"]] if r["object_id"] else []
    return kept(conn, pid, mids)


def kept(conn: sqlite3.Connection, pid: str, mids: list[str]) -> list[sqlite3.Row]:
    """(id, name) of those of `mids` that are still kept for later."""
    return conn.execute(
        "SELECT id, name FROM milestone m WHERE project_id = ? AND goal IS NOT NULL AND id IN (SELECT value FROM"
        " json_each(?)) AND NOT EXISTS (SELECT 1 FROM roadmap_item i WHERE i.project_id = m.project_id AND"
        " i.milestone_id = m.id) AND NOT EXISTS (SELECT 1 FROM milestone_round r WHERE r.project_id = m.project_id"
        " AND r.milestone_id = m.id AND r.status NOT IN ('closed', 'dropped')) ORDER BY position",
        (pid, db.dumps(mids))).fetchall()


def _print(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def answered(conn: sqlite3.Connection, pid: str, text: str, mids: list[str]) -> None:
    """Keep what goes on with the answer to a question of a planner that was told of `mids`. No commit."""
    audit.record(conn, pid, ANSWERED, "project", pid, {"note": _print(text), "milestones": mids},
                 actor_type="moshpit", actor_id="moshpit")


def answered_in(conn: sqlite3.Connection, pid: str, texts: list[str]) -> list[str]:
    """The milestones the answers among these notes for the planner go on with."""
    prints = db.dumps([_print(t) for t in texts])
    return [r["value"] for r in conn.execute(
        "SELECT j.value FROM audit_event e, json_each(e.detail, '$.milestones') j WHERE e.project_id = ? AND e.action = ?"
        " AND json_extract(e.detail, '$.note') IN (SELECT value FROM json_each(?))", (pid, ANSWERED, prints))]


def only_kept(conn: sqlite3.Connection, pid: str, mid: str) -> None:
    row = conn.execute("SELECT goal FROM milestone WHERE project_id = ? AND id = ?", (pid, mid)).fetchone()
    if not row:
        raise GateError(404, "NOT_FOUND", f"no milestone {mid}")
    if row["goal"] is None or conn.execute("SELECT 1 FROM roadmap_item WHERE project_id = ? AND milestone_id = ?",
                                           (pid, mid)).fetchone():
        raise GateError(409, "MILESTONE_STARTED", f"{mid} is in the plan already; only a milestone kept for later is "
                        "changed or removed here")
    if conn.execute("SELECT 1 FROM milestone_round WHERE project_id = ? AND milestone_id = ? AND status NOT IN"
                    " ('closed', 'dropped')", (pid, mid)).fetchone():
        raise GateError(409, "ROUND_OPEN", f"the round of {mid} is open: it is not changed, removed or planned until "
                        "the round ends")


def _write(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, what: str, actor_id: str,
           edit: Callable[[list[dict]], None], *, new_file: bool = False) -> None:
    """The end of each change: roadmap.yaml and its commit, the audit row, the commit. The caller holds the database
    write lock and has changed the row; a failure here rolls that back with the connection. `new_file`: no plan was
    written yet, so a roadmap.yaml that is not there starts empty."""
    pid, repo, rel = project["id"], Path(project["repo_path"]), ".moshpit/roadmap.yaml"
    with restoring(repo, [rel]) as wrote:  # read, write, commit: one step
        try:
            text = plan.read_roadmap(repo)
            doc = {"milestones": []} if text is None and new_file else yaml.safe_load(text or "")
            edit(doc["milestones"])
        except (ValueError, KeyError, TypeError, yaml.YAMLError):
            raise GateError(409, "ROADMAP_FILE_UNREADABLE", "roadmap.yaml cannot be read, so nothing was changed. "
                            "Ask the planner to write the plan again.") from None
        text = plan.roadmap_text(doc)
        plan.save_file(repo, rel, text, "ROADMAP_WRITE_FAILED")
        wrote[rel] = text.encode()
        commit = commit_paths(repo, [rel], f"{what.capitalize()} {mid}")
    audit.record(conn, pid, what, "milestone", mid, {"commit": commit}, actor_type="human", actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "plan", event="milestones")


def add(conn: sqlite3.Connection, bus: EventBus, project: dict, body: Future, *, actor_id: str) -> dict:
    pid = project["id"]
    db.begin_write(conn)
    if conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0] != "build":
        raise GateError(409, "WRONG_PHASE", "a milestone is kept for later only once the project is in Build")
    planned = conn.execute("SELECT 1 FROM roadmap_item WHERE project_id = ?", (pid,)).fetchone()
    if not planned and not came_with_code(conn, project["repo_path"]):
        raise GateError(409, "NO_PLAN", "there is no plan yet; keep a milestone for later once the planner has written it")
    same = conn.execute("SELECT id FROM milestone m WHERE project_id = ? AND name = ? AND goal IS NOT NULL"
                        " AND NOT EXISTS (SELECT 1 FROM roadmap_item i WHERE i.project_id = m.project_id AND"
                        " i.milestone_id = m.id) AND NOT EXISTS (SELECT 1 FROM milestone_round r WHERE"
                        " r.project_id = m.project_id AND r.milestone_id = m.id AND r.status NOT IN ('closed',"
                        " 'dropped')) ORDER BY position LIMIT 1", (pid, body.name)).fetchone()
    if same:  # already kept for later under this name: a double tick or a second tab keeps it once, not twice
        return {"id": same["id"]}
    taken = {r["id"] for r in conn.execute("SELECT id FROM milestone WHERE project_id = ?", (pid,))}
    taken_numbers = [int(m.group(1)) for i in taken if (m := re.fullmatch(r"M(\d{1,6})", i))]
    number = db.next_id(conn, pid, "milestone")
    while number <= max(taken_numbers, default=0):  # the planner numbers its own: go past them
        number = db.next_id(conn, pid, "milestone")
    mid = f"M{number}"
    conn.execute("INSERT INTO milestone (project_id, id, name, position, goal, features) VALUES (?,?,?,"
                 " (SELECT COALESCE(MAX(position), -1) + 1 FROM milestone WHERE project_id = ?), ?, ?)",
                 (pid, mid, body.name, pid, body.goal, db.dumps(body.features)))
    _write(conn, bus, project, mid, "added future milestone", actor_id, lambda ms: ms.append(_entry(mid, body)),
           new_file=not planned)
    return {"id": mid}


def edit(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, body: Future, *, actor_id: str) -> dict:
    db.begin_write(conn)
    only_kept(conn, project["id"], mid)
    features = db.dumps(body.features)
    # a changed goal or features ends a go-ahead for good: writing the old text back does not revive it
    conn.execute("UPDATE milestone SET name = ?, go_ahead = CASE WHEN goal = ? AND features = ? THEN go_ahead END,"
                 " goal = ?, features = ? WHERE project_id = ? AND id = ?",
                 (body.name, body.goal, features, body.goal, features, project["id"], mid))

    def change(ms: list[dict]) -> None:
        ms[:] = [{**m, **_entry(mid, body)} if m.get("id") == mid else m for m in ms]
    _write(conn, bus, project, mid, "changed future milestone", actor_id, change)
    return {"id": mid}


def remove(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, *, actor_id: str) -> dict:
    db.begin_write(conn)
    only_kept(conn, project["id"], mid)
    conn.execute("DELETE FROM milestone WHERE project_id = ? AND id = ?", (project["id"], mid))

    def drop(ms: list[dict]) -> None:
        ms[:] = [m for m in ms if m.get("id") != mid]
    _write(conn, bus, project, mid, "removed future milestone", actor_id, drop)
    return {"id": mid}
