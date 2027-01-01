"""A person's go-ahead for the lead of an autonomous project to start one kept milestone.

Only the page gives it: there is no agent tool. It is kept as a fingerprint of the goal and the features it was given
for, so a change of either ends it, and any start of the milestone's round uses it up."""

import hashlib
import logging
import sqlite3
from typing import TYPE_CHECKING

from moshpit import audit, db, stops
from moshpit.events import EventBus
from moshpit.flow import future, plan, rounds
from moshpit.flow.discovery import publish
from moshpit.gates.errors import GateError

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

log = logging.getLogger(__name__)
STEP = "go-ahead notice"
TOLD = "told lead of go-ahead"
GAVE = "gave go-ahead"


def _mark(goal: str, features: str) -> str:
    return hashlib.sha256(db.dumps([goal, features]).encode()).hexdigest()


def given(conn: sqlite3.Connection, pid: str) -> set[str]:
    """The milestones whose go-ahead holds: given for the goal and the features they have now."""
    return {r["id"] for r in conn.execute("SELECT id, goal, features, go_ahead FROM milestone WHERE project_id = ?"
                                          " AND go_ahead IS NOT NULL", (pid,))
            if r["go_ahead"] == _mark(r["goal"], r["features"])}


def set_go_ahead(conn: sqlite3.Connection, bus: EventBus, project: dict, mid: str, on: bool, *, actor_id: str) -> dict:
    pid = project["id"]
    db.begin_write(conn)
    if on and conn.execute("SELECT autonomy FROM project WHERE id = ?", (pid,)).fetchone()[0] != "autonomous":
        raise GateError(409, "NOT_AUTONOMOUS", "only an autonomous project has a lead that starts a milestone")
    future.only_kept(conn, pid, mid)
    row = conn.execute("SELECT goal, features FROM milestone WHERE project_id = ? AND id = ?", (pid, mid)).fetchone()
    conn.execute("UPDATE milestone SET go_ahead = ? WHERE project_id = ? AND id = ?",
                 (_mark(row["goal"], row["features"]) if on else None, pid, mid))
    audit.record(conn, pid, GAVE if on else "took back go-ahead", "milestone", mid, {}, actor_type="human",
                 actor_id=actor_id)
    conn.commit()
    publish(bus, pid, "plan", event="milestones")
    return {"id": mid}


def take(conn: sqlite3.Connection, pid: str, mid: str) -> str | None:
    """Use the go-ahead up: what was kept, for `give_back`. No commit."""
    kept = conn.execute("SELECT go_ahead FROM milestone WHERE project_id = ? AND id = ?", (pid, mid)).fetchone()[0]
    conn.execute("UPDATE milestone SET go_ahead = NULL WHERE project_id = ? AND id = ?", (pid, mid))
    return kept


def give_back(conn: sqlite3.Connection, pid: str, mid: str, kept: str | None) -> None:
    """A start that never happened leaves the go-ahead as it was. No commit."""
    conn.execute("UPDATE milestone SET go_ahead = ? WHERE project_id = ? AND id = ?", (kept, pid, mid))


def _next(conn: sqlite3.Connection, pid: str) -> str | None:
    """The first milestone kept for later, in roadmap order."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM milestone WHERE project_id = ?", (pid,))]
    return next((r["id"] for r in future.kept(conn, pid, ids)), None)


def check(conn: sqlite3.Connection, project: dict, mid: str) -> None:
    """Refuse a start by the lead that the go-ahead does not cover. Called under the database write lock."""
    pid = project["id"]
    if project["autonomy"] != "autonomous":
        raise GateError(409, "NOT_AUTONOMOUS", "a person starts the milestones of this project")
    if other := rounds.open_round(conn, pid):
        raise GateError(409, "ROUND_OPEN", f"the round of {other['milestone_id']} is open; one milestone starts at a time")
    if (first := _next(conn, pid)) != mid:
        raise GateError(409, "NOT_NEXT", f"only the next milestone kept for later is started: {first or 'none is kept'}")
    if mid not in given(conn, pid):
        raise GateError(409, "NO_GO_AHEAD", f"no person's go-ahead holds for {mid}; it is given on the roadmap page")
    open_ = [r["id"] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ?", (pid,))
             if not plan.item_done(conn, pid, r["id"])]
    if open_:
        raise GateError(409, "WORK_OPEN", f"planned work is not done yet ({', '.join(open_[:5])}); wait until it is")


async def tell_lead(flow: "FlowService", pid: str) -> None:
    """Tell the lead, once for each go-ahead, that the next milestone can be started now."""
    if any(t.get_name() == f"{STEP} {pid}" and not t.done() for t in flow.background):
        return
    with flow.conn() as c:
        p = flow.project(c, pid)
        if flow.get_mgr().closing or stops.killed(c, pid) or p["current_phase"] != "build" or not (mid := _next(c, pid)):
            return
        try:
            check(c, p, mid)
        except GateError:
            return
        if c.execute("SELECT 1 FROM audit_event WHERE project_id = ?1 AND action = ?2 AND object_id = ?3 AND id >"
                     " (SELECT COALESCE(MAX(id), 0) FROM audit_event WHERE project_id = ?1 AND action = ?4 AND"
                     " object_id = ?3)", (pid, TOLD, mid, GAVE)).fetchone():
            return
    text = (f"The planned work is done and a person gave the go-ahead for {mid}. Start it with "
            f"moshpit_start_milestone(\"{mid}\"). That starts the analyst on this one change.")

    async def tell() -> None:
        try:
            if await flow._ask_lead(pid, text, due=lambda: mid in _due(flow, pid)):
                return  # the lead did not take it: a later step tells it again
        except GateError as e:  # such as a lead moshpit no longer starts by itself: told once somebody has
            log.info("the lead of %s was not told of the go-ahead: %s", pid, e.message)
            return
        with flow.conn() as c:
            audit.record(c, pid, TOLD, "milestone", mid, {}, actor_type="moshpit", actor_id="moshpit")
            c.commit()

    flow._spawn(tell(), name=f"{STEP} {pid}")


def _due(flow: "FlowService", pid: str) -> set[str]:
    with flow.conn() as c:
        return given(c, pid)
