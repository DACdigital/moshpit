"""Future milestones: a name, a goal and rough features a person keeps for later. They have no items and no tasks, so
nothing picks them up. Only the page adds, changes and removes them: there is no agent tool."""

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


ASKED = "asked kept plan"  # object: the milestone a person asked to have planned, "" once that ask is over


class Future(BaseModel):
    """What a person writes. Shown as text, and given to agents as data."""
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1, max_length=500)
    features: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=10)


def _entry(mid: str, body: Future) -> dict:
    return {"id": mid, "name": body.name, "goal": body.goal, "features": body.features, "items": []}


def ask(conn: sqlite3.Connection, pid: str, mid: str, actor_type: str, actor_id: str) -> None:
    """Record what a person asked to have planned (`mid`), or that nothing is asked for any more (""). No commit."""
    audit.record(conn, pid, ASKED, "milestone", mid, {}, actor_type=actor_type, actor_id=actor_id)


def asked(conn: sqlite3.Connection, pid: str) -> sqlite3.Row | None:
    """(id, name) of the kept milestone a person asked to have planned, while it is still kept."""
    return conn.execute(
        "SELECT id, name FROM milestone m WHERE project_id = ? AND goal IS NOT NULL AND id = (SELECT object_id FROM"
        " audit_event WHERE project_id = m.project_id AND action = ? ORDER BY id DESC LIMIT 1) AND NOT EXISTS (SELECT 1"
        " FROM roadmap_item i WHERE i.project_id = m.project_id AND i.milestone_id = m.id)", (pid, ASKED)).fetchone()


def only_kept(conn: sqlite3.Connection, pid: str, mid: str) -> None:
    row = conn.execute("SELECT goal FROM milestone WHERE project_id = ? AND id = ?", (pid, mid)).fetchone()
    if not row:
        raise GateError(404, "NOT_FOUND", f"no milestone {mid}")
    if row["goal"] is None or conn.execute("SELECT 1 FROM roadmap_item WHERE project_id = ? AND milestone_id = ?",
                                           (pid, mid)).fetchone():
        raise GateError(409, "MILESTONE_STARTED", f"{mid} is in the plan already; only a milestone kept for later is "
                        "changed or removed here")


def _write(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, what: str, actor_id: str,
           edit: Callable[[list[dict]], None]) -> None:
    """The end of each change: roadmap.yaml and its commit, the audit row, the commit. The caller holds the database
    write lock and has changed the row; a failure here rolls that back with the connection."""
    pid, repo, rel = project["id"], Path(project["repo_path"]), ".moshpit/roadmap.yaml"
    with restoring(repo, [rel]) as wrote:  # read, write, commit: one step
        try:
            doc = yaml.safe_load(plan.read_roadmap(repo) or "")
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
    if not conn.execute("SELECT 1 FROM roadmap_item WHERE project_id = ?", (pid,)).fetchone():
        raise GateError(409, "NO_PLAN", "there is no plan yet; keep a milestone for later once the planner has written it")
    taken = {r["id"] for r in conn.execute("SELECT id FROM milestone WHERE project_id = ?", (pid,))}
    taken_numbers = [int(m.group(1)) for i in taken if (m := re.fullmatch(r"M(\d{1,6})", i))]
    number = db.next_id(conn, pid, "milestone")
    while number <= max(taken_numbers, default=0):  # the planner numbers its own: go past them
        number = db.next_id(conn, pid, "milestone")
    mid = f"M{number}"
    conn.execute("INSERT INTO milestone (project_id, id, name, position, goal, features) VALUES (?,?,?,"
                 " (SELECT COALESCE(MAX(position), -1) + 1 FROM milestone WHERE project_id = ?), ?, ?)",
                 (pid, mid, body.name, pid, body.goal, db.dumps(body.features)))
    _write(conn, bus, project, mid, "added future milestone", actor_id, lambda ms: ms.append(_entry(mid, body)))
    return {"id": mid}


def edit(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, body: Future, *, actor_id: str) -> dict:
    db.begin_write(conn)
    only_kept(conn, project["id"], mid)
    conn.execute("UPDATE milestone SET name = ?, goal = ?, features = ? WHERE project_id = ? AND id = ?",
                 (body.name, body.goal, db.dumps(body.features), project["id"], mid))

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
