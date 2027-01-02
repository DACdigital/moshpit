"""The autonomous flow from Discovery to Build. Nothing of it runs while AUTOPILOT is off.

`advance` reads the project, finds the one next step and takes it. It keeps no state in memory but a lock per
project: the version, the gate, the failed tries and a give-up are all in the database. A step is tried at most
TRIES times; then moshpit writes why it stopped, tells the lead once and waits for a person's start.
"""

import asyncio
import json
import logging
import sqlite3
from collections.abc import Collection
from typing import TYPE_CHECKING

from moshpit import audit, db, stops
from moshpit.flow import discovery
from moshpit.gates.errors import GateError
from moshpit.privacy import agent_text, scrub_paths

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

AUTOPILOT = True
log = logging.getLogger(__name__)
TRIES = 3
FREE_WAITS = 3  # ends of a planner of a first plan that are no try, while the lead has its question
WAITED, FAILED = "autopilot waited for the lead", "autopilot try failed"
SPEC_ROUNDS = 3  # lead rejects of one spec, after which no planner starts for the rejected specs
DISCOVERY_REJECTS = 3  # lead rejects of the Discovery gate in a row before moshpit stops the rounds
# Somebody was faster or the step has to wait: no give-up, a later call looks again.
WAIT_CODES = frozenset({*stops.CODES, "AGENT_BUSY", "DESIGN_STARTED", "DESIGN_SAVING", "GATE_OPEN", "WRONG_PHASE",
                        "PHASE_NOT_ACTIVE"})
# Per step: the roles whose stop holds it, and the phase whose reopening does.
HELD_ROLES = {"design": ("designer",), "design_gate": ("designer",), "planning": ("planner",),
              "discovery_gate": ("analyst", "architect")}
HELD_PHASE = {"design": "design", "design_gate": "design", "planning": "build", "discovery_gate": "discovery"}
CREW = ("analyst", "architect", "fetcher")  # who writes Discovery; the lead judges it
REMINDED = (*discovery.DOC_OF_ROLE, "lead")  # each with its own count of reminders
REMINDER = ("Note from moshpit, not from a person: Discovery is not finished. Do what is left of your part now. If you"
            " cannot go on without an answer, ask a blocking question.")


def lock(flow: "FlowService", pid: str) -> asyncio.Lock:
    """One step of a project at a time: `advance` and the routes where a person takes a step hold it."""
    return flow.step_locks.setdefault(pid, asyncio.Lock())


async def advance(flow: "FlowService", pid: str) -> None:
    """Take the next step of the project, if it is moshpit's to take."""
    if not AUTOPILOT:
        return
    async with lock(flow, pid):
        flow.store_tries(pid)  # first: a failed try that is not stored would make the tries endless
        with stops.by_moshpit():  # a call made inside a person's request does not pass a stop or a pause
            with flow.conn() as c:
                _, remind = _discovery_step(flow, c, pid)
            sent: set[str] = set()
            for role in remind:
                flow._bg(_remind(flow, pid, role, sent), "send reminder", pid)
            await _design(flow, pid)
            await _planning(flow, pid)
            await _unchanged_specs(flow, pid)
            from moshpit.flow import go_ahead  # not at import time: the gates import this module

            await go_ahead.tell_lead(flow, pid)


async def _planning(flow: "FlowService", pid: str) -> None:
    """Start the planner of a project in Build that has no plan."""
    mgr = flow.get_mgr()
    with flow.conn() as c:
        p = flow.project(c, pid)
        if mgr.closing or p["autonomy"] != "autonomous" or p["current_phase"] != "build":
            return
        if planned(c, pid) or held(c, pid, "planning") or gave_up(c, pid, "planning"):
            return
        if mgr.role_busy(pid, "planner", or_idle=True):  # running, queued for a slot, or waiting for someone
            return
        count, reason = _failed(c, pid, "planning")
        if count >= TRIES:
            reason = _asked_in_vain(c, pid, count) or reason
    if count >= TRIES:
        give_up(flow, pid, "planning", reason, count)
        return
    if flow._waiting_notes(pid):  # an answer that was kept while the lead had a question goes with the start
        await flow.deliver_planner_notes(pid)
        if mgr.role_busy(pid, "planner", or_idle=True):
            return
    try:
        await flow.start_planning(pid)  # a run that does not start counts itself (`on_run_failed`)
    except GateError as e:
        if e.code not in WAIT_CODES:
            give_up(flow, pid, "planning", e.message, 0)


async def _unchanged_specs(flow: "FlowService", pid: str) -> None:
    """The planner that got the notes is over and a rejected spec is as it was: a try, then the notes again."""
    from moshpit.gates import approvals  # not at import time: the gates import this module
    from moshpit.flow import stall
    mgr = flow.get_mgr()
    with flow.conn() as c:
        p = flow.project(c, pid)
        if mgr.closing or p["autonomy"] != "autonomous" or p["current_phase"] != "build":
            return
        if held(c, pid, "planning") or specs_rejected_out(c, pid) or mgr.role_busy(pid, "planner", or_idle=True):
            return
        waits = stall.noted_items(c, pid, waiting=True)  # not tried yet: the planner gets these after the build
        back = [i for i in approvals.specs_sent_back(c, pid) if i not in waits]
    if not back or flow._waiting_notes(pid):  # a note on its way has its own delivery
        return
    with flow.conn() as c:
        last, run_id = _notes_given(c, pid)
        if not run_id or _given_up_since(c, pid, last):
            return
        run = c.execute("SELECT exit_reason FROM run WHERE project_id = ? AND id = ?", (pid, run_id)).fetchone()
        gate = c.execute("SELECT id FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'rejected'"
                         " ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()["id"]
    step = f"replan:{gate}"  # the tries count anew with each reject
    if not (run and run["exit_reason"] == "interrupted by restart"):
        flow._count_try(pid, run_id, "the planner ended without changing the spec", step)
    with flow.conn() as c:
        count = tries(c, pid, step)
    if count >= TRIES:
        give_up(flow, pid, "spec_review", f"the planner ended {count} times without changing {', '.join(back)}", count)
        return
    await flow.replan_unchanged(pid, back)


def _notes_given(c: sqlite3.Connection, pid: str) -> tuple[int, str | None]:
    """The run that last got the planner notes, unless a person started the planner since."""
    row = c.execute("SELECT id, action, object_id FROM audit_event WHERE project_id = ? AND action IN"
                    " ('gave planner the notes', 'started planning') ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    if not row or row["action"] != "gave planner the notes":
        return 0, None
    return row["id"], row["object_id"]


def _given_up_since(c: sqlite3.Connection, pid: str, event: int) -> str | None:
    row = c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'autopilot gave up' AND"
                    " object_id = 'spec_review' AND id > ?", (pid, event)).fetchone()
    return json.loads(row["detail"])["reason"] if row else None


def unchanged_gave_up(c: sqlite3.Connection, pid: str) -> str | None:
    """Why moshpit stopped asking the planner to change a rejected spec, while that still holds."""
    last, run_id = _notes_given(c, pid)
    return _given_up_since(c, pid, last) if run_id else None


def specs_rejected_out(c: sqlite3.Connection, pid: str) -> bool:
    """The lead has used up its rejects of specs: a person takes the next step."""
    from moshpit.gates import approvals  # not at import time: the gates import this module
    return approvals.lead_spec_rounds(c, pid)[0] >= SPEC_ROUNDS


def planned(conn: sqlite3.Connection, pid: str) -> bool:
    """A plan has a task. A cancelled one counts: a person or a replan cancelled it, so planning again is theirs."""
    return conn.execute("SELECT 1 FROM task WHERE project_id = ?", (pid,)).fetchone() is not None


def discovery_gate(flow: "FlowService", c: sqlite3.Connection, pid: str) -> str | None:
    """The gate at the end of Discovery: raise it once everything for it is there. Returns what is missing, else
    None. When nobody works on what is missing and no reminder is left (see `_owed`), moshpit gives up with it as the
    reason; reminders go out from `advance`. `c` has no transaction open. A person who signs at the same moment is
    refused or refuses this call: `sign_discovery` allows one open gate."""
    return _discovery_step(flow, c, pid)[0]


def _discovery_step(flow: "FlowService", c: sqlite3.Connection, pid: str) -> tuple[str | None, dict[str, str]]:
    """(what `discovery_gate` returns, the reminder to send to each role)."""
    remind: dict[str, str] = {}
    if gave_up(c, pid, "discovery_gate") and _moved_since_give_up(c, pid) and not rejected_out(c, pid):
        clear(c, pid, "discovery_gate")
        c.commit()
    try:
        missing, stuck, remind = _discovery(flow, c, pid)
    except GateError as e:
        missing = stuck = None if e.code in WAIT_CODES else e.message
    finally:
        if c.in_transaction:  # a refused sign leaves its write transaction open
            c.rollback()
    if stuck:
        _mark_silent(flow, c, pid, True)
        give_up(flow, pid, "discovery_gate", stuck, 0)
    return missing, remind


async def _remind(flow: "FlowService", pid: str, role: str, sent: set[str]) -> None:
    """Send the role its reminder: to its idle run, else to a new one. A background step, because the sending can wait,
    such as for a paused seat: the lock of the project is free meanwhile, and `step_on_way` keeps the next call from a
    second one. So it looks again before every try to send. The try is stored before the first one. `sent`:
    the roles that this step reminds; their work is no reason to leave out the others."""
    from moshpit.runs.manager import RunError  # not at import time: the manager imports the gates

    def due() -> str | None:
        with flow.conn() as c:
            text = _discovery(flow, c, pid, sending=role, sent=sent)[2].get(role)
        (sent.add if text else sent.discard)(role)
        return text

    if not (text := due()):
        return
    flow._count_try(pid, f"reminder {db.new_uid()}", f"the {role} was reminded", f"discovery_{role}")
    flow.store_tries(pid)  # raises when it cannot: then nothing goes out
    try:
        if role != "lead":
            await flow._deliver(pid, role, text, due=lambda: bool(due()))
        else:
            with flow.conn() as c:  # first: the text names who acts next
                _mark_silent(flow, c, pid, False)
                text = f"{text}\n{flow.verdict_prompt(c, flow.project(c, pid))}"
            if await flow._ask_lead(pid, text, due=lambda: bool(due())):
                raise GateError(409, "LEAD_BUSY", "the lead did not take the message")
    except Exception as e:  # the try is used; a later call looks again
        log.warning("the %s of %s could not be reminded", role, pid, exc_info=True)
        if isinstance(e, (RunError, GateError)):
            reason = _line(e.message)
        else:
            reason = f"an unexpected error ({type(e).__name__})"
            flow.step_failed(pid)
        with flow.conn() as c:
            _record(c, pid, "autopilot reminder failed", f"discovery_{role}", {"reason": reason})
            c.commit()


def _mark_silent(flow: "FlowService", c: sqlite3.Connection, pid: str, silent: bool) -> None:
    """What the page says of the lead while its verdict is missing: "did not answer", or at work on it."""
    p = flow.project(c, pid)
    if discovery.state(c, p)["stage"] == "verdict":
        discovery.set_state(c, p, flow.bus, lead_silent=silent)


def _discovery(flow: "FlowService", c: sqlite3.Connection, pid: str, *, sending: str | None = None,
               sent: Collection[str] = ()) -> tuple[str | None, str | None, dict[str, str]]:
    """(what is missing, why nobody will bring it, the reminders that are due). `sending`: a look from the step that sends
    this role its reminder. It raises no gate, and neither that step, its own try nor the work of the roles in `sent`
    is in the way."""
    mgr = flow.get_mgr()
    p = flow.project(c, pid)
    if mgr.closing or p["autonomy"] != "autonomous" or p["current_phase"] != "discovery":
        return None, None, {}
    if held(c, pid, "discovery_gate") or gave_up(c, pid, "discovery_gate"):
        return None, None, {}
    from moshpit.gates import approvals  # not at import time: the gates import this module
    if rejected_out(c, pid) and not c.execute(  # an open gate here is one a person raised
            "SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND gate = 'phase' AND"
            " json_extract(payload, '$.phase_id') = 'discovery'", (pid,)).fetchone():
        why = f"the lead rejected the Discovery gate {DISCOVERY_REJECTS} times, that was the last round"
        said = " ".join(scrub_paths(approvals.lead_rejects(c, pid, "discovery")[1] or "").split()).rstrip(".")
        if said:  # cut here, between words: the whole line has room for 300 characters
            from moshpit.digest import cut_words  # not at import time: the digest imports this module

            why += ". The lead's last words: "
            why += cut_words(said, 300 - len(why))
        return why, why, {}
    st = discovery.state(c, p)
    if st["stage"] == "not_started" or _cutting(flow, pid) or _gate_stands(c, pid, st):
        return None, None, {}
    missing = _missing(c, p, st)
    if busy := [r for r in CREW if r not in sent and mgr.role_busy(pid, r, open_asks=False)]:
        return f"{missing or 'Discovery is not settled'}; the {busy[0]} is working", None, {}
    if c.execute("SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND gate IN ('question', 'stuck')"
                 " AND json_extract(payload, '$.blocking')", (pid,)).fetchone():
        return "a blocking question is open", None, {}
    if not missing:
        if sending:
            return None, None, {}
        if flow.sign_discovery(c, pid)["outcome"] == "denied":
            return "a gate rule refuses the Discovery gate", "a gate rule refuses the Discovery gate", {}
        return None, None, {}
    if st["stage"] == "verdict" and mgr.lead_working(pid, p["lead_role"]):
        return f"{missing}; the lead is working", None, {}
    for role in (*CREW, p["lead_role"]):  # not complete: an answer may be what it needs
        if question := open_question(c, pid, role):
            return question[1], None, {}
    if not sending and flow.step_on_way(pid):
        return f"{missing}; a step is on its way", None, {}
    owed = _owed(flow, c, p, st)
    if "lead" in owed and (hold := _lead_held(flow, c, p)):
        return f"{missing}; {hold}", None, {}
    left = {role: text for role, text in owed.items() if role == sending or tries(c, pid, f"discovery_{role}") < TRIES}
    if not left:
        why = "; ".join([missing, *_not_delivered(c, pid)])
        return missing, why, {}
    return missing, None, {r: text for r, text in left.items() if not mgr.role_busy(pid, r)}  # an open ask waits


def rejected_out(c: sqlite3.Connection, pid: str) -> bool:
    """The lead has used up its rejects of the Discovery gate: only a person takes the next step."""
    from moshpit.gates import approvals  # not at import time: the gates import this module
    return approvals.lead_rejects(c, pid, "discovery")[0] >= DISCOVERY_REJECTS


def _cutting(flow: "FlowService", pid: str) -> bool:
    """A person's cut of the analyst or the architect is on its way: it is stored only once the CLI has answered."""
    mgr = flow.get_mgr()
    return any((lv := mgr.live.get((pid, flow.live_run(pid, role)))) and lv.cut_by_person for role in CREW)


def lacking(c: sqlite3.Connection, p: dict) -> list[str]:
    """The required sections and the estimate that the gate still lacks."""
    out = [f"the {doc} lacks {', '.join(m)}" for doc in discovery.DOCS if (m := discovery.missing_required(c, p, doc))]
    if discovery.read_estimate(p["repo_path"]) is None:
        out.append("there is no estimate")
    return out


def _missing(c: sqlite3.Connection, p: dict, st: dict) -> str | None:
    """What the gate still needs, in one line."""
    out = lacking(c, p)
    if not discovery.ready_verdict(st):
        unmarked = [r for r, done in (("analyst", st["ba_ready"]), ("architect", st["architect_ready"])) if not done]
        said = " ".join(((st["verdict"] or {}).get("summary") or "").split())[:300].rstrip(".")
        out.append({
            "working": "not marked ready: " + ", ".join(f"the {r}'s document" for r in unmarked),
            "challenge": "a challenge is missing",
            "verdict": _no_verdict(c, p["id"], st),
        }.get(st["stage"]) or "the lead's last verdict is not yet" + (f": {said}" if said else ""))
    return "; ".join(out) or None


def _no_verdict(c: sqlite3.Connection, pid: str, st: dict) -> str:
    from moshpit.lead import silent_give_up_line  # not at import time: lead imports this module

    if not st["lead_silent"]:
        return "the lead's verdict is missing"
    if silent_give_up_line(c, pid):  # nobody was asked
        return "the lead stopped and was not started again"
    return "the lead did not answer the verdict ask"


def _not_delivered(c: sqlite3.Connection, pid: str) -> list[str]:
    """Why a role's last reminder did not reach it, for each role where it did not."""
    out = []
    for role in REMINDED:
        r = c.execute("SELECT action, detail FROM audit_event WHERE project_id = ? AND object_type = 'autopilot' AND"
                      " object_id = ? AND action IN ('autopilot try failed', 'autopilot reminder failed')"
                      " ORDER BY id DESC LIMIT 1", (pid, f"discovery_{role}")).fetchone()
        if r and r["action"] == "autopilot reminder failed":
            out.append(f"the {role} could not be reminded: {json.loads(r['detail'])['reason']}")
    return out


def _owed(flow: "FlowService", c: sqlite3.Connection, p: dict, st: dict) -> dict[str, str]:
    """What each role still has to bring for the gate, as the text to remind it with. The lead owes the verdict once
    the analyst and the architect owe nothing."""
    out = {}
    for role, doc in discovery.DOC_OF_ROLE.items():
        ready = st["ba_ready" if role == "analyst" else "architect_ready"]
        todo = []
        if sections := discovery.missing_required(c, p, doc):
            todo.append(f"Your {doc} lacks required sections: {', '.join(sections)}.")
        if role == "architect" and discovery.read_estimate(p["repo_path"]) is None:
            todo.append("There is no estimate: write it with moshpit_estimate_write.")
        if st["stage"] == "working" and not ready:
            todo.append("Your document is not marked ready. Finish it, then call moshpit_discovery_ready.")
            if note := _round_note(c, p["id"]):
                todo.append(f"This round is about: {note}")
        if st["stage"] == "challenge" and not st["ba_challenged" if role == "analyst" else "architect_challenged"]:
            todo.append(flow.challenge_prompt(c, p, role))
        if todo:
            out[role] = "\n".join([REMINDER, *todo])
    if st["stage"] == "verdict" and not out:
        out["lead"] = REMINDER  # the verdict ask is added when it goes out
    return out


def _lead_held(flow: "FlowService", c: sqlite3.Connection, p: dict) -> str | None:
    """Why the lead is not reminded of the verdict for now, else None: a stop, a pause, a cut, or moshpit gave up on the
    lead and no person has started it since."""
    from moshpit.lead import silent_give_up_line  # not at import time: it imports this module

    pid = p["id"]
    if gone := silent_give_up_line(c, pid, flow.get_mgr()):
        return gone
    agent = c.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = ? AND def_status = 'active' ORDER BY id",
                      (pid, p["lead_role"])).fetchone()
    if why := stops.blocked(c, pid, task_id=None, agent_id=agent["id"] if agent else "", lead=True, person=False,
                            handoff=False):
        return why[1]
    mgr = flow.get_mgr()
    if cut(c, pid, p["lead_role"]) or any(mgr.live[k].cut_by_person for k in mgr.lead_runs(pid)):
        return "You cut the lead's turn. Send it a message."
    return None


def _round_note(c: sqlite3.Connection, pid: str) -> str | None:
    """The note that opened the running round: the lead's fix round, a send back or a reject."""
    r = c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'started discovery_analyst' AND"
                  " json_type(detail, '$.note') IS NOT NULL ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    return r and json.loads(r["detail"])["note"]


def new_crew_round(conn: sqlite3.Connection, pid: str, who: tuple[str, str], **note: str) -> None:
    """A message came (no `note`) or a new round starts: the reminders count anew. `who` is the (actor type, id) that
    caused it. No commit."""
    for role in REMINDED:
        audit.record(conn, pid, f"started discovery_{role}", "discovery", role, note, actor_type=who[0], actor_id=who[1])


def _gate_stands(c: sqlite3.Connection, pid: str, st: dict) -> bool:
    """The newest Discovery gate holds the step: while it is open, and after it was withdrawn or rejected for as long
    as the ready verdict it was raised on is there. A reject is stored before that verdict is cleared."""
    g = c.execute("SELECT id, status FROM approval WHERE project_id = ? AND gate = 'phase' AND"
                  " json_extract(payload, '$.phase_id') = 'discovery' ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()
    if not g or g["status"] not in ("withdrawn", "rejected"):
        return bool(g) and g["status"] == "open"
    return discovery.ready_verdict(st) and not c.execute(
        "SELECT 1 FROM audit_event WHERE project_id = ?1 AND action = 'wrote verdict' AND id > (SELECT id FROM"
        " audit_event WHERE project_id = ?1 AND action = 'raised approval' AND object_id = ?2)",
        (pid, g["id"])).fetchone()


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
        if mgr.closing or p["autonomy"] != "autonomous" or not design.is_open(c, pid):
            return
        version = design.current_version(c, pid)
        g = _gate(c, pid, version) if version else None
        rejected = g is not None and g["status"] == "rejected" and g["decider_kind"] == "lead"  # the next version is due
        step = "design_gate" if version and not rejected and design.finished(c, pid, version) else "design"
        if held(c, pid, step) or gave_up(c, pid, step) or mgr.role_busy(pid, "designer"):
            return
        if version and design.gated(c, pid, version):
            return  # the version is at its gate or approved
        count, reason = (0, "") if rejected else _failed(c, pid, step)  # a new version counts from zero
    if step == "design_gate" and version:  # a gate step always has one
        await _gate_step(flow, pid, version)
        return
    if count >= TRIES:
        give_up(flow, pid, step, reason, count)
        return
    if rejected and (run := flow.live_run(pid, "designer")):  # left open from before the switch to autonomous
        await flow._stop_idle_run(pid, run)
        await flow._wait_run_end(pid, run)
    try:
        if rejected:
            await asyncio.to_thread(flow._next_version, pid, by_moshpit=True)
        await flow.start_design(pid)  # a run that does not start counts itself (`on_run_failed`)
    except GateError as e:
        if e.code not in WAIT_CODES:
            give_up(flow, pid, step, e.message, 0)


async def _gate_step(flow: "FlowService", pid: str, version: int) -> None:
    """Ask the architect about the finished version once, then raise its gate: with the note, or why there is none."""
    wait, missing = await _architect(flow, pid, version)
    if wait:
        return
    with flow.conn() as c:
        try:
            refused = flow.approve_design(c, pid, version, no_note=missing)["outcome"] == "denied"
        except GateError as e:
            c.rollback()
            if e.code not in WAIT_CODES:
                give_up(flow, pid, "design_gate", e.message, 0)
            return
    if refused:
        give_up(flow, pid, "design_gate", "a gate rule refuses the design gate", 0)


async def _architect(flow: "FlowService", pid: str, version: int) -> tuple[bool, str | None]:
    """(wait, why there is no note). A note counts when it was written after the last saved screen."""
    from moshpit.flow import design

    mgr = flow.get_mgr()
    with flow.conn() as c:
        since = c.execute(  # the last screen; a copy nobody wrote into has none
            "SELECT id, ts FROM audit_event WHERE project_id = ? AND (action = 'wrote mockup' AND object_id LIKE ? OR"
            " action = ? AND object_id = ?) ORDER BY action = 'wrote mockup' DESC, id DESC LIMIT 1",
            (pid, f"v{version}/%", design.FINISHED, f"v{version}")).fetchone()
        note = design.get_feasibility(c, pid, version)
        if note and note.get("ts", "") >= since["ts"]:
            return False, None
        if mgr.role_busy(pid, "architect"):
            return True, None
        if c.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = 'asked for feasibility' AND"
                     " object_id = ? AND id > ?", (pid, f"v{version}", since["id"])).fetchone():
            return False, "ended without a note"
        agent = c.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'architect' AND def_status ="
                          " 'active'", (pid,)).fetchone()
        if not agent:
            return False, "missing"
        if stops.blocked(c, pid, task_id=None, agent_id=agent["id"], lead=False, person=False, handoff=False):
            return False, "stopped"
    try:
        run = await flow.request_feasibility(pid, version)
    except Exception as e:  # noqa: BLE001 - the note is extra: the gate goes on without it and says so
        if getattr(e, "code", None) in WAIT_CODES:
            return True, None
        log.warning("the architect was not asked about v%s of %s", version, pid, exc_info=True)
        return False, "refused"
    return (True, None) if run else (False, "refused")  # nothing was asked: the gate step decides


def _gate(conn: sqlite3.Connection, pid: str, version: int | None = None) -> sqlite3.Row | None:
    """The newest design gate, of one version or of any."""
    return conn.execute(
        "SELECT status, decider_kind FROM approval WHERE project_id = ? AND gate = 'phase' AND"
        " json_extract(payload, '$.phase_id') = 'design' AND (? IS NULL OR json_extract(payload, '$.version') = ?)"
        " ORDER BY rowid DESC LIMIT 1", (pid, version, version)).fetchone()


def held(conn: sqlite3.Connection, pid: str, step: str) -> str | None:
    """Why moshpit leaves this step alone for now, else None: a stop, a pause, or a person in charge."""
    agents = [r["id"] for r in conn.execute(
        "SELECT id FROM agent WHERE project_id = ? AND def_status = 'active' AND role_id IN"
        " (SELECT value FROM json_each(?))", (pid, json.dumps(HELD_ROLES.get(step, ()))))]
    for agent in agents or [""]:  # with no agent, a Kill and a pause still hold
        if why := stops.blocked(conn, pid, task_id=None, agent_id=agent, lead=False, person=False, handoff=False):
            return why[1]
    phase = HELD_PHASE.get(step, "")
    for role in HELD_ROLES.get(step, ()):
        if cut(conn, pid, role):
            again = "" if phase == "discovery" else "; once its run is over, start it"
            return f"You cut the {role}'s turn. Send it a message{again}."
        if phase != "discovery" and (question := open_question(conn, pid, role)):  # Discovery reads its own questions
            return question[1]
    if conn.execute("SELECT 1 FROM phase WHERE project_id = ? AND id = ? AND status = 'reopened'",
                    (pid, phase)).fetchone():
        return f"a person reopened {phase.capitalize()}"
    if phase != "design":
        return None
    version = conn.execute("SELECT MAX(version) FROM design_version WHERE project_id = ?", (pid,)).fetchone()[0]
    g = version and _gate(conn, pid, version)
    if g and (g["status"] in ("approved", "withdrawn", "reversed")
              or g["status"] == "rejected" and g["decider_kind"] != "lead"):
        return "a person decided the design gate"
    return None


def cut(conn: sqlite3.Connection, pid: str, role: str) -> bool:
    """A person cut a turn of the role's newest run, and no person sent it a message since and no new run started."""
    row = conn.execute(
        "SELECT e.action FROM audit_event e WHERE e.project_id = ? AND e.object_type = 'run' AND e.action IN"
        " ('cut a turn', 'went on after a cut turn') AND e.object_id = (SELECT r.id FROM run r JOIN agent a ON"
        " a.project_id = r.project_id AND a.id = r.agent_id WHERE r.project_id = ? AND a.role_id = ?"
        " ORDER BY r.rowid DESC LIMIT 1) ORDER BY e.id DESC LIMIT 1", (pid, pid, role)).fetchone()
    return bool(row) and row["action"] == "cut a turn"


def lead_has_question(conn: sqlite3.Connection, pid: str) -> bool:
    """The lead has a question of the planner that the plan waits for."""
    question = open_question(conn, pid, "planner")
    return question is not None and question[0] == "lead"


def open_question(conn: sqlite3.Connection, pid: str, role: str) -> tuple[str, str] | None:
    """Who has to answer a question that the role's work waits for ("lead" or "you"), and the line that says so. A
    question the agent goes on without (not blocking, or sent in a list: it has a number) holds nothing, but the
    planner of a first plan waits while the lead has one. One that another role asked first holds too, once a run of
    this role asked the same. It looks at the role, not at the task: right for a role with one piece of work
    (designer, planner), too wide for the Build crew, where one builder's question would hold every task."""
    row = conn.execute(
        "SELECT q.mode FROM approval q WHERE q.project_id = ? AND EXISTS (SELECT 1 FROM agent a WHERE"
        " a.project_id = q.project_id AND a.role_id = ? AND (a.id = q.agent_id OR a.id IN (SELECT r.agent_id FROM run r"
        " JOIN json_each(q.payload, '$.folded_runs') f ON f.value = r.id WHERE r.project_id = q.project_id)))"
        " AND q.status = 'open' AND (q.gate = 'stuck' AND (json_extract(q.payload, '$.number') IS NULL"
        " OR q.mode = 'lead' AND ?) OR q.gate = 'question'"
        " AND json_extract(q.payload, '$.blocking')) ORDER BY q.mode = 'lead', q.rowid LIMIT 1",
        (pid, role, role == "planner" and not planned(conn, pid))).fetchone()  # a first plan waits for the lead's answer
    if not row:
        return None
    who = "lead" if row["mode"] == "lead" else "you"
    return who, f"The {role}'s question waits for {'the lead' if who == 'lead' else 'your answer'}."


def _since_anew(conn: sqlite3.Connection, pid: str, step: str, action: str) -> list:
    """The audit rows of `action` since a person last started the step or its give-up was cleared."""
    return conn.execute(
        "SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'autopilot' AND object_id = ? AND"
        " action = ? AND id > COALESCE((SELECT MAX(id) FROM audit_event WHERE project_id = ? AND"
        " (action = ? OR action = 'autopilot give-up cleared' AND object_id = ? OR action = 'started design version'"
        " AND ? = 'design')), 0) ORDER BY id",
        (pid, step, action, pid, f"started {step}", step, step)).fetchall()


def _failed(conn: sqlite3.Connection, pid: str, step: str) -> tuple[int, str]:
    """The failed tries since the count began anew, and the newest reason."""
    rows = _since_anew(conn, pid, step, FAILED)
    return len(rows), json.loads(rows[-1]["detail"])["reason"] if rows else ""


def _asked_in_vain(conn: sqlite3.Connection, pid: str, tries: int) -> str | None:
    """Why the planner is given up when it waited for the lead on the way: how often it ran, and its last question."""
    waits = len(_since_anew(conn, pid, "planning", WAITED))
    last = waits and conn.execute(
        "SELECT payload FROM approval WHERE project_id = ? AND gate = 'stuck' AND json_extract(payload, '$.asked_by')"
        " = 'planner' ORDER BY json_extract(payload, '$.number') DESC LIMIT 1", (pid,)).fetchone()
    if not last:
        return None
    from moshpit.digest import cut_words  # not at import time: digest imports this module
    question = json.loads(last["payload"])
    return (f"the planner wrote no plan in {tries + waits} runs and asked the lead questions. The last one: "
            f"Q-{question['number']} {cut_words(' '.join(agent_text(question['question']).split()), 170)}")


def tries(conn: sqlite3.Connection, pid: str, step: str) -> int:
    return _failed(conn, pid, step)[0]


def _record(conn: sqlite3.Connection, pid: str, action: str, step: str, detail: dict) -> None:
    audit.record(conn, pid, action, "autopilot", step, detail, actor_type="moshpit", actor_id="moshpit")


def _line(reason: str) -> str:
    return " ".join(scrub_paths(reason).split())[:300]


def try_failed(conn: sqlite3.Connection, pid: str, step: str, run_id: str, reason: str) -> None:
    """Count a run that ended without the step's result, once per run. A planner of a first plan whose question the
    lead has is let off as a wait the first FREE_WAITS times. No commit."""
    if conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action IN (?, ?) AND"
                    " json_extract(detail, '$.run') = ?", (pid, FAILED, WAITED, run_id)).fetchone():
        return
    waits = lead_has_question(conn, pid) \
        and len(_since_anew(conn, pid, step, WAITED)) < FREE_WAITS
    _record(conn, pid, WAITED if waits else FAILED, step, {"run": run_id, "reason": _line(reason)})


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


def person_started_planning(conn: sqlite3.Connection, pid: str, actor: str) -> None:
    """A person started the planner: the tries count anew and the step is moshpit's again. No commit."""
    audit.record(conn, pid, "started planning", "roadmap", "roadmap", {}, actor_id=actor)
    clear(conn, pid, "planning")
    clear(conn, pid, "spec_review")
