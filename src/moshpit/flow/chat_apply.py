"""Apply an accepted card of the chat. moshpit checks it again and starts the planner, which may write only what the
card lists (in a milestone with a new item, it may add more). When every line is in the plan, moshpit writes the brief
texts itself. The planner is tried once for a card; only a stop or a pause, or another plan writer, make it wait.

Where a card stands is read from the audit log, so it is the same after a restart: `replan run` names the planner run
of a card (a handoff or a resume of that run belongs to it too), `applied proposal` or `card not applied` end it."""

import hashlib
import json
import logging
import sqlite3
from collections import Counter
from typing import TYPE_CHECKING

from moshpit import audit, stops
from moshpit.flow import chat_change, discovery, plan_scope, replan
from moshpit.flow.gitio import snapshot
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

APPLIED, NOT_APPLIED = "applied proposal", "card not applied"
BY = {"actor_type": "moshpit", "actor_id": "moshpit"}
log = logging.getLogger(__name__)


def scope(card: dict) -> plan_scope.Scope:
    """What the planner of a card may write: the items it changes or cuts, and the milestones that get new items."""
    changes = card["changes"]
    return plan_scope.Scope(items=frozenset(c["item"] for c in changes if c["kind"] in ("changed", "cut")),
                            new_in=frozenset(c["milestone"] for c in changes if c["kind"] == "new"))


def cuts(card: dict) -> list[str]:
    return [c["item"] for c in card["changes"] if c["kind"] == "cut"]


def card_of_run(conn: sqlite3.Connection, pid: str, run_id: str | None) -> tuple[str, dict] | None:
    """(approval id, card) of the card that run `run_id` writes for, else None. The run of the card, and every run
    that goes on from it, keeps the card. Refused once the card is finished."""
    row = conn.execute(
        "WITH RECURSIVE back(id) AS (SELECT ? UNION SELECT COALESCE(r.resumed_from, r.handoff_from) FROM run r"
        " JOIN back ON r.id = back.id WHERE r.project_id = ?) SELECT object_id FROM audit_event WHERE project_id = ?"
        " AND action = ? AND json_extract(detail, '$.run_id') IN (SELECT id FROM back) ORDER BY id DESC LIMIT 1",
        (run_id, pid, pid, replan.ACTION)).fetchone()
    card = approvals.get(conn, pid, row["object_id"])["payload"].get("card") if row else None
    if not card:
        return None
    if conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_id = ? AND action IN (?,?)",
                    (pid, row["object_id"], APPLIED, NOT_APPLIED)).fetchone():
        raise GateError(409, "CARD_ENDED", f"card {row['object_id']} is finished: its planner writes nothing more")
    return row["object_id"], card


def refuse_beyond(conn: sqlite3.Connection, pid: str, card: dict, plan_doc: dict) -> None:
    """What the scope of the card's items does not say: a card moves nothing and removes only what it cuts."""
    gone, cut = plan_doc.get("remove"), cuts(card)
    if isinstance(gone, list) and (extra := [x for x in gone if x not in cut]):
        raise GateError(409, "OUT_OF_SCOPE", f"plan.remove names {extra[0]}: the card does not cut it, so this is "
                        "outside what was accepted")
    at = {r[0]: r[1] for r in conn.execute("SELECT id, milestone_id FROM roadmap_item WHERE project_id = ?", (pid,))}
    sent = plan_doc.get("milestones")
    for m in sent if isinstance(sent, list) else []:
        items = m.get("items") if isinstance(m, dict) else None
        for it in items if isinstance(items, list) else []:
            iid = str(it.get("id")) if isinstance(it, dict) else None
            if iid in at and at[iid] != str(m.get("id")):
                raise GateError(409, "OUT_OF_SCOPE", f"item {iid} is in {at[iid]}: a card moves nothing")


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
    """Take the accepted cards of a project as far as they go now, oldest first. Safe to call at any time and again:
    a planner run is noted before anything else can run, so a card gets one."""
    while True:
        with flow.conn() as c:
            waiting = _open_cards(c, pid)
        if not (waiting and await _step(flow, pid, waiting[0])):
            break  # a planner writes, or nothing is left


def _run_of(conn: sqlite3.Connection, pid: str, aid: str) -> str | None:
    """The planner run of the card; None before the first start and after a start that failed."""
    row = conn.execute("SELECT action, detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action IN"
                       " (?,?) ORDER BY id DESC LIMIT 1", (pid, aid, replan.ACTION, replan.NOT_STARTED)).fetchone()
    return json.loads(row["detail"])["run_id"] if row and row["action"] == replan.ACTION else None


async def _step(flow: "FlowService", pid: str, aid: str) -> bool:
    """One card. True when it is finished; False while it, or the plan writer before it, is at work."""
    with flow.conn() as c:
        a, project = approvals.get(c, pid, aid), flow.project(c, pid)
        card = a["payload"]["card"]
        if run_id := _run_of(c, pid, aid):
            if replan.alive(c, pid, run_id, flow.coming_runs(pid)):
                return False
            _finish(flow, c, project, a, run_id)
            return True
        if flow.plan_writer(c, pid):
            return False
        if not card["changes"]:
            if why := _write_brief(flow, c, project, a):
                _fail(flow, c, pid, a, why)
            else:
                audit.record(c, pid, APPLIED, "approval", aid, {}, **BY)
                c.commit()
                _changed(flow, pid)
            return True
        try:  # the roadmap and the brief may be other ones than on the card
            chat_change.card(c, project, card["changes"], {})
            texts = [b["section"] for b in card["brief"]]
            if stale := discovery.changed_since(project["repo_path"], a["payload"]["seen"], texts):
                raise GateError(409, "TEXT_CHANGED", f"the text changed since it was read: {', '.join(stale)}")
        except (GateError, OSError, ReadError) as e:
            _fail(flow, c, pid, a, getattr(e, "message", None) or "the brief or the architecture cannot be read")
            return True
    return await _start_planner(flow, pid, a)


def _write_brief(flow: "FlowService", conn: sqlite3.Connection, project: dict, a: dict) -> str | None:
    """Write the brief texts of the card; why that could not be done, else None."""
    brief = a["payload"]["card"]["brief"]
    if not brief:
        return None
    try:
        discovery.apply_brief_changes(conn, flow.bus, project, {b["section"]: b["text"] for b in brief},
                                      a["payload"]["seen"], a["id"], **BY)
    except Exception as e:  # noqa: BLE001 - whatever it is, the card ends and says so: it is not tried for ever
        conn.rollback()
        log.warning("the brief texts of card %s were not written", a["id"], exc_info=e)
        return getattr(e, "message", None) or "the documents could not be written"
    return None


def _prints(conn: sqlite3.Connection, pid: str) -> dict[str, list]:
    """{item: [milestone, fingerprint of its title, spec, waits and tasks]} of the plan as it is."""
    specs = dict(conn.execute("SELECT item_id, body FROM spec WHERE project_id = ?", (pid,)).fetchall())
    out = {}
    for it in conn.execute("SELECT * FROM roadmap_item WHERE project_id = ?", (pid,)).fetchall():
        work = [[t["title"], t["owns"]] for t in conn.execute(
            "SELECT title, owns FROM task WHERE project_id = ? AND item_id = ? ORDER BY rowid", (pid, it["id"]))]
        what = json.dumps([it["title"], specs.get(it["id"]), it["after_items"], work])
        out[it["id"]] = [it["milestone_id"], hashlib.sha256(what.encode()).hexdigest()]
    return out


def _missing(conn: sqlite3.Connection, pid: str, aid: str, card: dict) -> str | None:
    """What of the card is not in the plan, against the plan as it was when the planner started."""
    was = json.loads(conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?"
                                  " ORDER BY id DESC LIMIT 1", (pid, aid, replan.STARTED)).fetchone()[0])["was"]
    now = _prints(conn, pid)
    out = []
    for mid, asked in sorted(Counter(c["milestone"] for c in card["changes"] if c["kind"] == "new").items()):
        got = sum(1 for iid, (m, _) in now.items() if m == mid and iid not in was)
        if got < asked:
            out.append(f"added {got} of {asked} item(s) to {mid}")
    if same := [c["item"] for c in card["changes"] if c["kind"] == "changed" and now.get(c["item"]) == was[c["item"]]]:
        out.append(f"did not change {', '.join(same)}")
    if left := [iid for iid in cuts(card) if iid in now]:
        out.append(f"left {', '.join(left)} in the plan")
    return f"the planner {', '.join(out)}" if out else None


def _new_tasks(conn: sqlite3.Connection, pid: str, aid: str) -> list[str]:
    """The tasks of the plan that were not there when the planner of the card started."""
    had = json.loads(conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?"
                                  " ORDER BY id DESC LIMIT 1", (pid, aid, replan.STARTED)).fetchone()[0])["tasks_before"]
    return [r[0] for r in conn.execute("SELECT id FROM task WHERE project_id = ? AND status != 'cancelled'"
                                       " ORDER BY rowid", (pid,)) if r[0] not in had]


def _changed(flow: "FlowService", pid: str) -> None:
    """A card moved on: the pages that show it read again."""
    flow.bus.publish({"project_id": pid, "run_id": None, "kind": "chat"})


def _finish(flow: "FlowService", conn: sqlite3.Connection, project: dict, a: dict, run_id: str) -> None:
    """The planner of the card ended: is every line in the plan? Only then are the brief texts written."""
    pid, aid, card = project["id"], a["id"], a["payload"]["card"]
    if why := _missing(conn, pid, aid, card):
        why += "; the brief was not changed" if card["brief"] else ""
    elif why := _write_brief(flow, conn, project, a):
        why = f"the plan was changed, but the brief texts were not: {why}"
    if why:
        _fail(flow, conn, pid, a, why)
        return
    audit.record(conn, pid, APPLIED, "approval", aid, {"run_id": run_id, "tasks": _new_tasks(conn, pid, aid)}, **BY)
    conn.commit()
    _changed(flow, pid)


def _fail(flow: "FlowService", conn: sqlite3.Connection, pid: str, a: dict, why: str) -> None:
    audit.record(conn, pid, NOT_APPLIED, "approval", a["id"], {"reason": why}, **BY)
    conn.commit()
    _changed(flow, pid)
    flow._later(flow._tell_lead_proposal, pid, a["id"],
                f"The accepted card {a['id']} ({a['payload']['title']}) could not be applied in full: {why}. Tell the "
                "person in the chat, and make a new card if the change is still wanted.")


def _prompt(project: dict, a: dict) -> str:
    pl = a["payload"]
    data = snapshot(project["repo_path"], ".moshpit/roadmap.yaml")
    return "\n".join([
        f"Replan for project '{project['name']}' after the person accepted card {a['id']} of the chat (an accepted "
        "card). You are the planner.", f"{pl['title']}. Why: {pl['why']}", "", "The card:", pl["changes"], "",
        *(line for b in pl["card"]["brief"]
          for line in (f"New text of {b['title']} (moshpit writes it after your part):", b["text"], "")),
        "The current roadmap (.moshpit/roadmap.yaml):", data.decode() if data else "(no roadmap yet)", "",
        "Write only what the card lists with moshpit_plan_write: send only the milestones you change or add to, each "
        "with the same id and name, and in them only the items you change or add. Everything else is kept as it is, and "
        "a write outside the card is refused. For a cut item, first cancel its open tasks with "
        "moshpit_task_cancel(task_id, reason), then list its id in plan.remove (an empty milestones list is fine). "
        f"{plan_scope.RESEND} Then call moshpit_done."])


async def _start_planner(flow: "FlowService", pid: str, a: dict) -> bool:
    """As a replan of the lead, with the same rows in the audit log, so that the same guards hold while it runs. False
    while the planner works; True when none can be started, which ends the card. A stop or a pause is raised, so that
    the step is kept."""
    aid = a["id"]
    items = sorted(scope(a["payload"]["card"]).items)

    def begun(run_id: str) -> None:  # before the run can start: nothing sees the card without its run
        with flow.conn() as c:
            audit.record(c, pid, replan.ACTION, "approval", aid,
                         {"run_id": run_id, "agent_id": planner, "items": items}, **BY)
            c.commit()

    try:
        with flow.conn() as c:
            prompt = _prompt(flow.project(c, pid), a)
            planner = flow.pick_agent(c, pid, "planner")
            had = [r[0] for r in c.execute("SELECT id FROM task WHERE project_id = ?", (pid,))]
            audit.record(c, pid, replan.STARTED, "approval", aid,
                         {"planner": planner, "was": _prints(c, pid), "tasks_before": had}, **BY)
            c.commit()
        await flow._start(pid, "planner", prompt, on_run_id=begun)
    except BaseException as e:
        with flow.conn() as c:
            audit.record(c, pid, replan.NOT_STARTED, "approval", aid, {}, **BY)
            c.commit()
        if not isinstance(e, Exception) or getattr(e, "code", None) in stops.CODES:
            raise
        log.warning("the planner of card %s could not be started", aid, exc_info=e)
        with flow.conn() as c:
            _fail(flow, c, pid, a, getattr(e, "message", None) or "the planner could not be started")
        return True
    return False
