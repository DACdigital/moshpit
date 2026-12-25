"""The autonomous flow from Discovery to Build. Nothing of it runs while AUTOPILOT is off.

`advance` reads the project, finds the one next step and takes it. It keeps no state in memory but a lock per
project: the version, the gate, the failed tries and a give-up are all in the database. A step is tried at most
TRIES times; then moshpit writes why it stopped, tells the lead once and waits for a person's start.
"""

import asyncio
import json
import sqlite3
from typing import TYPE_CHECKING

from moshpit import audit, stops
from moshpit.flow import discovery
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

AUTOPILOT = False
TRIES = 3
DISCOVERY_REJECTS = 3  # lead rejects of the Discovery gate in a row before moshpit stops the rounds
# Somebody was faster or the step has to wait: no give-up, a later call looks again.
WAIT_CODES = frozenset({*stops.CODES, "AGENT_BUSY", "DESIGN_STARTED", "DESIGN_SAVING", "GATE_OPEN", "WRONG_PHASE",
                        "PHASE_NOT_ACTIVE"})
CREW = ("analyst", "architect", "fetcher")  # who writes Discovery; the lead judges it


def lock(flow: "FlowService", pid: str) -> asyncio.Lock:
    """One step of a project at a time: `advance` and the routes where a person takes a step hold it."""
    return flow.step_locks.setdefault(pid, asyncio.Lock())


async def advance(flow: "FlowService", pid: str) -> None:
    """Take the next step of the project, if it is moshpit's to take."""
    if not AUTOPILOT:
        return
    async with lock(flow, pid):
        with stops.by_moshpit():  # a call made inside a person's request does not pass a stop or a pause
            with flow.conn() as c:
                discovery_gate(flow, c, pid)
            await _design(flow, pid)


def discovery_gate(flow: "FlowService", c: sqlite3.Connection, pid: str) -> str | None:
    """The gate at the end of Discovery: raise it once everything for it is there. Returns what is missing, else
    None. When nobody works on what is missing, moshpit gives up with it as the reason. `c` has no transaction open.
    A person who signs at the same moment is refused or refuses this call: `sign_discovery` allows one open gate."""
    if gave_up(c, pid, "discovery_gate") and _moved_since_give_up(c, pid) and not rejected_out(c, pid):
        clear(c, pid, "discovery_gate")
        c.commit()
    try:
        missing, stuck = _discovery(flow, c, pid)
    except GateError as e:
        missing = stuck = None if e.code in WAIT_CODES else e.message
    finally:
        if c.in_transaction:  # a refused sign leaves its write transaction open
            c.rollback()
    if stuck:
        give_up(flow, pid, "discovery_gate", stuck, 0)
    return missing


def _discovery(flow: "FlowService", c: sqlite3.Connection, pid: str) -> tuple[str | None, str | None]:
    """(what is missing, why nobody will bring it)."""
    mgr = flow.get_mgr()
    p = flow.project(c, pid)
    if mgr.closing or p["autonomy"] != "autonomous" or p["current_phase"] != "discovery":
        return None, None
    if held(c, pid, "discovery_gate") or gave_up(c, pid, "discovery_gate"):
        return None, None
    if rejected_out(c, pid) and not c.execute(  # an open gate here is one a person raised
            "SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND gate = 'phase' AND"
            " json_extract(payload, '$.phase_id') = 'discovery'", (pid,)).fetchone():
        why = f"the lead rejected the Discovery gate {DISCOVERY_REJECTS} times, that was the last round"
        return why, why
    st = discovery.state(c, p)
    if st["stage"] == "not_started" or _raised_since_verdict(c, pid):
        return None, None
    missing = _missing(c, p, st)
    if busy := [r for r in CREW if mgr.role_busy(pid, r)]:
        return f"{missing or 'Discovery is not settled'}; the {busy[0]} is working", None
    if c.execute("SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND gate IN ('question', 'stuck')"
                 " AND json_extract(payload, '$.blocking')", (pid,)).fetchone():
        return "a blocking question is open", None
    if not missing:
        if flow.sign_discovery(c, pid)["outcome"] == "denied":
            return "a gate rule refuses the Discovery gate", "a gate rule refuses the Discovery gate"
        return None, None
    if st["stage"] == "verdict" and not st["lead_silent"] and mgr.role_busy(pid, "lead"):
        return f"{missing}; the lead is working", None
    return missing, missing


def rejected_out(c: sqlite3.Connection, pid: str) -> bool:
    """The lead has used up its rejects of the Discovery gate: only a person takes the next step."""
    return approvals.lead_rejects(c, pid, "discovery")[0] >= DISCOVERY_REJECTS


def _missing(c: sqlite3.Connection, p: dict, st: dict) -> str | None:
    """What the gate still needs, in one line."""
    out = [f"the {doc} lacks {', '.join(m)}" for doc in discovery.DOCS if (m := discovery.missing_required(c, p, doc))]
    if discovery.read_estimate(p["repo_path"]) is None:
        out.append("there is no estimate")
    if not discovery.ready_verdict(st):
        unmarked = [r for r, done in (("analyst", st["ba_ready"]), ("architect", st["architect_ready"])) if not done]
        out.append({
            "working": f"the {' and the '.join(unmarked)} has not marked the document ready",
            "challenge": "a challenge is missing",
            "verdict": "the lead did not answer the verdict ask" if st["lead_silent"] else "the lead's verdict is missing",
        }.get(st["stage"], "the lead's last verdict is not yet"))
    return "; ".join(out) or None


def _raised_since_verdict(c: sqlite3.Connection, pid: str) -> bool:
    """A Discovery gate is open, or one was raised after the last verdict: what became of it stands."""
    return c.execute(
        "SELECT 1 FROM approval a WHERE a.project_id = ?1 AND a.gate = 'phase' AND"
        " json_extract(a.payload, '$.phase_id') = 'discovery' AND (a.status = 'open' OR EXISTS (SELECT 1 FROM"
        " audit_event e WHERE e.project_id = ?1 AND e.action = 'raised approval' AND e.object_id = a.id AND e.id >"
        " COALESCE((SELECT MAX(id) FROM audit_event WHERE project_id = ?1 AND action = 'wrote verdict'), 0)))",
        (pid,)).fetchone() is not None


def _moved_since_give_up(c: sqlite3.Connection, pid: str) -> bool:
    """Somebody wrote something in Discovery after the last give-up of its gate."""
    return c.execute(
        "SELECT 1 FROM audit_event WHERE project_id = ?1 AND action IN ('updated discovery section', 'wrote estimate',"
        " 'marked document ready', 'wrote challenge', 'wrote verdict', 'sent back discovery') AND id > (SELECT MAX(id)"
        " FROM audit_event WHERE project_id = ?1 AND action = 'autopilot gave up' AND object_id = 'discovery_gate')",
        (pid,)).fetchone() is not None


async def _design(flow: "FlowService", pid: str) -> None:
    from moshpit.flow import design  # not at import time: the gates import this module

    mgr = flow.get_mgr()
    with flow.conn() as c:
        p = flow.project(c, pid)
        if mgr.closing or p["autonomy"] != "autonomous" or p["current_phase"] != "design":
            return
        version = design.current_version(c, pid)
        step = "design_gate" if version and design.finished(c, pid, version) else "design"
        if held(c, pid, step) or gave_up(c, pid, step) or mgr.role_busy(pid, "designer"):
            return
        if version and design.gated(c, pid, version):
            return  # the version is at its gate or approved
        if step == "design_gate":
            if _gate(c, pid, version):
                return
            try:
                refused = flow.approve_design(c, pid, version)["outcome"] == "denied"
            except GateError as e:
                c.rollback()
                if e.code not in WAIT_CODES:
                    give_up(flow, pid, step, e.message, 0)
                return
            if refused:
                give_up(flow, pid, step, "a gate rule refuses the design gate", 0)
            return
        count, reason = _failed(c, pid, step)
    if count >= TRIES:
        give_up(flow, pid, step, reason, count)
        return
    try:
        await flow.start_design(pid)  # a run that does not start counts itself (`on_run_failed`)
    except GateError as e:
        if e.code not in WAIT_CODES:
            give_up(flow, pid, step, e.message, 0)


def _gate(conn: sqlite3.Connection, pid: str, version: int | None = None) -> sqlite3.Row | None:
    """The newest design gate, of one version or of any."""
    return conn.execute(
        "SELECT status, decider_kind FROM approval WHERE project_id = ? AND gate = 'phase' AND"
        " json_extract(payload, '$.phase_id') = 'design' AND (? IS NULL OR json_extract(payload, '$.version') = ?)"
        " ORDER BY rowid DESC LIMIT 1", (pid, version, version)).fetchone()


def held(conn: sqlite3.Connection, pid: str, step: str) -> str | None:
    """Why moshpit leaves this step alone for now, else None: a stop, a pause, or a person in charge."""
    roles = ["analyst", "architect"] if step == "discovery_gate" else ["designer"]
    agents = [r["id"] for r in conn.execute(
        "SELECT id FROM agent WHERE project_id = ? AND role_id IN (SELECT value FROM json_each(?)) AND def_status ="
        " 'active'", (pid, json.dumps(roles)))]
    for agent in agents or [""]:  # with no agent, a Kill and a pause still hold
        if why := stops.blocked(conn, pid, task_id=None, agent_id=agent, lead=False, person=False, handoff=False):
            return why[1]
    if step == "discovery_gate":
        reopened = conn.execute("SELECT 1 FROM phase WHERE project_id = ? AND id = 'discovery' AND status = 'reopened'",
                                (pid,)).fetchone()
        return "a person reopened Discovery" if reopened else None
    if conn.execute("SELECT 1 FROM phase WHERE project_id = ? AND id = 'design' AND status = 'reopened'",
                    (pid,)).fetchone():
        return "a person reopened Design"
    version = conn.execute("SELECT MAX(version) FROM design_version WHERE project_id = ?", (pid,)).fetchone()[0]
    g = version and _gate(conn, pid, version)
    if g and (g["status"] in ("approved", "withdrawn", "reversed")
              or g["status"] == "rejected" and g["decider_kind"] != "lead"):
        return "a person decided the design gate"
    return None


def _failed(conn: sqlite3.Connection, pid: str, step: str) -> tuple[int, str]:
    """The failed tries since a person last started the step or its give-up was cleared, and the newest reason."""
    rows = conn.execute(
        "SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'autopilot' AND object_id = ? AND"
        " action = 'autopilot try failed' AND id > COALESCE((SELECT MAX(id) FROM audit_event WHERE project_id = ? AND"
        " (action = ? OR action = 'autopilot give-up cleared' AND object_id = ?)), 0) ORDER BY id",
        (pid, step, pid, f"started {step}", step)).fetchall()
    return len(rows), json.loads(rows[-1]["detail"])["reason"] if rows else ""


def tries(conn: sqlite3.Connection, pid: str, step: str) -> int:
    return _failed(conn, pid, step)[0]


def _record(conn: sqlite3.Connection, pid: str, action: str, step: str, detail: dict) -> None:
    audit.record(conn, pid, action, "autopilot", step, detail, actor_type="moshpit", actor_id="moshpit")


def _line(reason: str) -> str:
    return " ".join(scrub_paths(reason).split())[:300]


def try_failed(conn: sqlite3.Connection, pid: str, step: str, run_id: str, reason: str) -> None:
    """Count a run that ended without the step's result, once per run. No commit."""
    if not conn.execute(
            "SELECT 1 FROM audit_event WHERE project_id = ? AND action = 'autopilot try failed' AND"
            " json_extract(detail, '$.run') = ?", (pid, run_id)).fetchone():
        _record(conn, pid, "autopilot try failed", step, {"run": run_id, "reason": _line(reason)})


def gave_up(conn: sqlite3.Connection, pid: str, step: str) -> bool:
    row = conn.execute(
        "SELECT action FROM audit_event WHERE project_id = ? AND object_type = 'autopilot' AND object_id = ? AND"
        " action IN ('autopilot gave up', 'autopilot give-up cleared') ORDER BY id DESC LIMIT 1", (pid, step)).fetchone()
    return bool(row) and row["action"] == "autopilot gave up"


def give_up(flow: "FlowService", pid: str, step: str, reason: str, count: int) -> None:
    with flow.conn() as c:
        _record(c, pid, "autopilot gave up", step, {"reason": _line(reason), "tries": count})
        c.commit()
    flow.tell_lead_gave_up(pid, step, _line(reason))


def clear(conn: sqlite3.Connection, pid: str, step: str) -> None:
    """A person takes the step again: a give-up is over. No commit."""
    if gave_up(conn, pid, step):
        _record(conn, pid, "autopilot give-up cleared", step, {})


def person_started_design(conn: sqlite3.Connection, pid: str, actor: str) -> None:
    """A person started the designer: the tries count anew and both design steps are moshpit's again. No commit."""
    audit.record(conn, pid, "started design", "design", "design", {}, actor_id=actor)
    clear(conn, pid, "design")
    clear(conn, pid, "design_gate")
