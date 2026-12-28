"""Apply an accepted card of the chat. moshpit checks it again, writes the brief texts itself and starts the planner,
which may write only what the card lists. The planner is tried once for a card.

Where a card stands is read from the audit log, so it is the same after a restart: `replan run` names the planner run
of a card, `card written` says that run wrote the plan, `applied proposal` or `card not applied` end it."""

import json
import logging
import sqlite3
from typing import TYPE_CHECKING

from moshpit import audit
from moshpit.flow import chat_change, discovery, plan_scope, replan
from moshpit.flow.gitio import snapshot
from moshpit.gates import approvals
from moshpit.gates.errors import GateError

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

log = logging.getLogger(__name__)

APPLIED, NOT_APPLIED, WRITTEN = "applied proposal", "card not applied", "card written"
BY = {"actor_type": "moshpit", "actor_id": "moshpit"}


def scope(card: dict) -> plan_scope.Scope:
    """What the planner of a card may write: the items it changes or cuts, and the milestones that get new items."""
    changes = card["changes"]
    return plan_scope.Scope(items=frozenset(c["item"] for c in changes if c["kind"] in ("changed", "cut")),
                            new_in=frozenset(c["milestone"] for c in changes if c["kind"] == "new"))


def card_of_run(conn: sqlite3.Connection, pid: str, agent_id: str, run_id: str | None) -> tuple[str, dict] | None:
    """(approval id, card) of the card the planner run `run_id` writes for, else None. The run keeps its card after it
    is finished, so a late write of it is limited too."""
    row = conn.execute("SELECT object_id FROM audit_event WHERE project_id = ? AND action = ? AND"
                       " json_extract(detail, '$.run_id') = ? ORDER BY id DESC LIMIT 1", (pid, replan.ACTION, run_id)).fetchone()
    aid = row["object_id"] if row else replan.starting(conn, pid, agent_id)  # the planner may be quicker than the row
    if not aid:
        return None
    card = approvals.get(conn, pid, aid)["payload"].get("card")
    return (aid, card) if card else None


def _open_cards(conn: sqlite3.Connection, pid: str) -> list[str]:
    """The accepted cards that are not finished, oldest first."""
    return [r["id"] for r in conn.execute(
        "SELECT id FROM approval a WHERE project_id = ? AND gate = 'proposal' AND status = 'approved'"
        " AND json_extract(payload, '$.card') IS NOT NULL AND NOT EXISTS (SELECT 1 FROM audit_event e WHERE"
        " e.project_id = a.project_id AND e.object_id = a.id AND e.action IN (?,?)) ORDER BY a.rowid",
        (pid, APPLIED, NOT_APPLIED))]


def projects(conn: sqlite3.Connection) -> list[str]:
    ids = [r[0] for r in conn.execute("SELECT DISTINCT project_id FROM approval WHERE gate = 'proposal'"
                                      " AND status = 'approved' AND json_extract(payload, '$.card') IS NOT NULL")]
    return [pid for pid in ids if _open_cards(conn, pid)]


async def apply(flow: "FlowService", pid: str) -> None:
    """Take the accepted cards of a project as far as they go now. Safe to call at any time and again."""
    async with flow.cards_lock:  # one at a time: a card gets one planner
        with flow.conn() as c:
            waiting = _open_cards(c, pid)
        for aid in waiting:
            if not await _step(flow, pid, aid):
                return  # a planner writes: the next card waits for its end


def _run_of(conn: sqlite3.Connection, pid: str, aid: str) -> str | None:
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?"
                       " ORDER BY id DESC LIMIT 1", (pid, aid, replan.ACTION)).fetchone()
    return json.loads(row["detail"])["run_id"] if row else None


async def _step(flow: "FlowService", pid: str, aid: str) -> bool:
    """One card. False while it, or the plan writer before it, is at work."""
    with flow.conn() as c:
        a, project = approvals.get(c, pid, aid), flow.project(c, pid)
        card = a["payload"]["card"]
        if run_id := _run_of(c, pid, aid):
            state = flow.replan_state(c, pid)
            if state and state["proposal"] == aid:
                return False
            _finish(flow, c, pid, aid, card, run_id)
            return True
        if flow.plan_writer(c, pid):
            return False
        try:
            if card["changes"]:
                chat_change.card(c, project, card["changes"], {})  # the roadmap may be another one than on the card
            if card["brief"]:
                discovery.apply_brief_changes(c, flow.bus, project, {b["section"]: b["text"] for b in card["brief"]},
                                              a["payload"]["seen"], aid, **BY)
        except GateError as e:
            c.rollback()
            _fail(flow, c, pid, a, e.message)
            return True
        if not card["changes"]:
            audit.record(c, pid, APPLIED, "approval", aid, {}, **BY)
            c.commit()
            return True
    await _start_planner(flow, pid, a)
    return False


def _finish(flow: "FlowService", conn: sqlite3.Connection, pid: str, aid: str, card: dict, run_id: str) -> None:
    """The planner of the card ended: did it do what only it can do?"""
    written = conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ? AND"
                           " json_extract(detail, '$.run_id') = ?", (pid, aid, WRITTEN, run_id)).fetchone()
    there = {r[0] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ?", (pid,))}
    left = sorted(c["item"] for c in card["changes"] if c["kind"] == "cut" and c["item"] in there)
    if written and not left:
        audit.record(conn, pid, APPLIED, "approval", aid, {"run_id": run_id}, **BY)
        conn.commit()
        return
    why = f"the planner left {', '.join(left)} in the plan" if written else "the planner ended without writing the plan"
    _fail(flow, conn, pid, approvals.get(conn, pid, aid), why)


def _fail(flow: "FlowService", conn: sqlite3.Connection, pid: str, a: dict, why: str) -> None:
    audit.record(conn, pid, NOT_APPLIED, "approval", a["id"], {"reason": why}, **BY)
    conn.commit()
    flow._later(flow._tell_lead_proposal, pid, a["id"],
                f"The accepted card {a['id']} ({a['payload']['title']}) could not be applied: {why}. Tell the person in "
                "the chat, and make a new card if the change is still wanted.")


def _prompt(project: dict, a: dict) -> str:
    pl = a["payload"]
    data = snapshot(project["repo_path"], ".moshpit/roadmap.yaml")
    return "\n".join([
        f"Replan for project '{project['name']}' after the person accepted card {a['id']} of the chat (an accepted "
        "card). You are the planner.", f"{pl['title']}. Why: {pl['why']}", "", "The card:", pl["changes"], "",
        "The current roadmap (.moshpit/roadmap.yaml):", data.decode() if data else "(no roadmap yet)", "",
        "Write only what the card lists with moshpit_plan_write: send only the milestones you change or add to, each "
        "with the same id and name, and in them only the items you change or add. Everything else is kept as it is, and "
        "a write outside the card is refused. For a cut item, first cancel its open tasks with "
        "moshpit_task_cancel(task_id, reason), then list its id in plan.remove (an empty milestones list is fine). "
        f"{plan_scope.RESEND} Then call moshpit_done."])


async def _start_planner(flow: "FlowService", pid: str, a: dict) -> None:
    """As a replan of the lead, with the same rows in the audit log, so that the same guards hold while it runs."""
    aid = a["id"]
    with flow.conn() as c:
        project = flow.project(c, pid)
        prompt = _prompt(project, a)
        planner = flow.pick_agent(c, pid, "planner")
        audit.record(c, pid, replan.STARTED, "approval", aid, {"planner": planner}, **BY)
        c.commit()
    try:
        run = await flow._start(pid, "planner", prompt)
    except BaseException:
        with flow.conn() as c:
            audit.record(c, pid, replan.NOT_STARTED, "approval", aid, {}, **BY)
            c.commit()
        raise
    with flow.conn() as c:
        audit.record(c, pid, replan.ACTION, "approval", aid, {"run_id": run["id"], "agent_id": run["agent_id"],
                                                             "items": sorted(scope(a["payload"]["card"]).items)}, **BY)
        c.commit()
