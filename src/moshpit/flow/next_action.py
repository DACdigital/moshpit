"""Your move: the one next action of a project, with phase bar and progress (spec M4 4.4).

Pure reading of the database (and the run queue when a RunManager is given). First matching rule wins.
"""

import json
import sqlite3
import time
from datetime import datetime

from moshpit import commands, seat
from moshpit.flow import (acceptance, autopilot, buildstart, design, discovery, discovery_next, done, forge_flow, future, github_main,
                          github_wait, plan, plan_run, replan, retry, rounds, stall, waiver)
from moshpit.gates import approvals, routing
from moshpit.gates.errors import GateError
from moshpit.integrations import review_post
from moshpit.privacy import safe_text, unseen

FUN = {"discovery": "Soundcheck", "design": "Album art", "build": "The tour"}
AUTOPILOT_STEPS = {"discovery": ("discovery_gate",), "design": ("design", "design_gate"), "build": ("planning",)}
STALL_S = 15 * 60  # a task with no change for this long while no agent works is listed as stalled


def _now() -> float:
    return time.time()


def _day_time(at: float) -> str:
    d = datetime.fromtimestamp(at)  # the local clock, as "2 Jan, 02:00"
    return f"{d.day} {d:%b}, {d:%H:%M}"


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else _now()
    except ValueError:
        return _now()


def _phase_status(db_status: str) -> str:
    return "done" if db_status == "done" else "pending" if db_status == "pending" else "active"


def _progress(c: sqlite3.Connection, project: dict, phase: str) -> dict:
    pid = project["id"]
    if phase == "discovery":
        docs = [discovery.get_doc(c, project, d) for d in discovery.DOCS]
        done, total = sum(d["required_complete"] for d in docs), sum(d["required_total"] for d in docs)
        return {"done": done, "total": total, "label": f"{done} of {total} brief and architecture sections"}
    if phase == "design":
        versions = c.execute("SELECT COUNT(*) FROM design_version WHERE project_id = ?", (pid,)).fetchone()[0]
        comments = design.list_comments(c, pid)
        n_open = sum(1 for x in comments if x["status"] == "open")
        if not versions:
            return {"done": 0, "total": 1, "label": "no design version yet"}
        if not design.read_screens(project["repo_path"], design.current_version(c, pid) or 0):
            return {"done": 0, "total": 1, "label": "no screens in the design yet"}
        total = len(comments) or 1
        done = len(comments) - n_open if comments else 1
        return {"done": done, "total": total, "label": f"{versions} version(s), {n_open} open comment(s)"}
    tasks = [r["status"] for r in c.execute("SELECT status FROM task WHERE project_id = ? AND status != 'cancelled'", (pid,))]
    done = tasks.count("done")
    return {"done": done, "total": len(tasks), "label": f"{done} of {len(tasks)} tasks"}


def _stuck_cause(c: sqlite3.Connection, pid: str, tid: str) -> str:
    """The note of the transition that made the task stuck, or "stuck" when it has none."""
    for r in c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                       " AND action = 'changed task status' ORDER BY rowid DESC", (pid, tid)):
        d = json.loads(r["detail"] or "{}")
        if d.get("to") == "stuck":
            return d.get("note") or "stuck"
    return "stuck"


def _waits_for(c: sqlite3.Connection, pid: str, tid: str, status: str) -> str:
    """What a task in building or review waits for while no agent works on it."""
    if status == "building":
        return "no builder is running"
    rev = c.execute("SELECT verdict FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
                    (pid, tid)).fetchone()
    return ("approved, but no merge was requested" if rev and rev["verdict"] == "approve"
            else "no review is running" if not rev else "review asked for changes, nobody is fixing them")


def _open_task(c: sqlite3.Connection, project: dict) -> tuple[str, str, str] | None:
    """(title, detail, whom it waits on) for the first task in building or review, so that the card never says "All quiet" over it."""
    pid = project["id"]
    t = c.execute("SELECT * FROM task WHERE project_id = ? AND status IN ('building', 'review') ORDER BY rowid LIMIT 1",
                  (pid,)).fetchone()
    if not t:
        return None
    gate = c.execute("SELECT gate FROM approval WHERE project_id = ? AND task_id = ? AND status = 'open' AND mode = 'lead'",
                     (pid, t["id"])).fetchone()
    why = (f"the lead has not decided its {gate['gate']}" if gate
           else t["status"] == "review" and acceptance.merge_wait(c, project, dict(t))
           or _waits_for(c, pid, t["id"], t["status"]))
    return f"{t['id']} waits in {t['status']}", f"{t['title']}: {why}.", "agents" if gate else "you"


def stalled(c: sqlite3.Connection, pid: str, busy: int, invariant: set[str] | None = None) -> list[dict]:
    """Tasks in building, review or stuck with no change for STALL_S while no agent works and no gate waits for
    them. Two approved tasks once waited 35 minutes for a merge request that nobody made, and nothing showed it.
    A stuck task is listed at once, busy crew or not: its hint is the cause moshpit wrote when it got stuck.
    The Your move card reads this list too, so the card and the panel cannot disagree.
    `invariant`: ids of tasks that break the stalled invariant (see stall.find): listed at once, whatever the idle time."""
    invariant = invariant or set()
    project = dict(c.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone())
    # these wait for a command the card names: the card says it, so they are not stalled
    waiting = set(acceptance.waiting_tasks(c, pid)) if acceptance.command_wait(c, project) else set()
    # reviewed tests that merge after the code wait on purpose; the code tasks have their own rows
    waiting |= {t["id"] for t in acceptance.tests_in_review(c, project)
                if acceptance.merge_wait(c, project, t) and acceptance.reviewed_commit(c, project, t["id"])
                and c.execute(acceptance.OPEN_BUILDER, (pid, t["item_id"])).fetchone()}
    gated = {r[0] for r in c.execute("SELECT task_id FROM approval WHERE project_id = ? AND status = 'open' AND "
                                     "task_id IS NOT NULL", (pid,))}
    out = []
    project = dict(c.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone())
    for t in c.execute("SELECT id, item_id, role_id, title, status, created_at FROM task WHERE project_id = ? AND status IN "
                       "('building', 'review', 'stuck') ORDER BY rowid", (pid,)):
        if t["id"] in gated or t["id"] in waiting:
            continue
        last = c.execute("SELECT MAX(created_at) FROM audit_event WHERE project_id = ? AND object_type = 'task' AND "
                         "object_id = ?", (pid, t["id"])).fetchone()[0] or t["created_at"]
        idle_s = _now() - _ts(last)
        if t["status"] != "stuck" and t["id"] not in invariant and (busy or idle_s <= STALL_S):
            continue
        hint = (_stuck_cause(c, pid, t["id"]) if t["status"] == "stuck" else
                t["status"] == "review" and acceptance.merge_wait(c, project, dict(t))
                or _waits_for(c, pid, t["id"], t["status"]))
        out.append({"id": t["id"], "title": t["title"], "status": t["status"], "minutes": int(idle_s // 60),
                    "hint": hint})
    out.sort(key=lambda x: x["status"] != "stuck")  # stuck first, then creation order (the sort is stable)
    return out


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _gave_up(conn: sqlite3.Connection, pid: str, phase: str) -> str | None:
    """The reason moshpit gave up on a step of this phase. Per step the newest of its two audit rows counts."""
    for step in AUTOPILOT_STEPS.get(phase, ()):
        r = conn.execute("SELECT action, detail FROM audit_event WHERE project_id = ? AND object_type = 'autopilot'"
                         " AND object_id = ? AND action IN ('autopilot gave up', 'autopilot give-up cleared')"
                         " ORDER BY id DESC LIMIT 1", (pid, step)).fetchone()
        if r and r["action"] == "autopilot gave up":
            return json.loads(r["detail"])["reason"]
    return None


def _design_is_moshpits(conn: sqlite3.Connection, pid: str, version: int | None) -> bool:
    """False once the gate of the latest version puts a person in charge: open, approved, rejected by a person,
    withdrawn or reversed. Without a gate, or after the lead rejected it, the next step is moshpit's."""
    g = conn.execute("SELECT status, decider_kind FROM approval WHERE project_id = ? AND gate = 'phase' AND"
                     " json_extract(payload, '$.phase_id') = 'design' AND json_extract(payload, '$.version') = ?"
                     " ORDER BY rowid DESC LIMIT 1", (pid, version)).fetchone()
    return not g or (g["status"], g["decider_kind"]) == ("rejected", "lead")


# The two exit reasons a failed start leaves, said in words: a code is not for a person.
_START_WORDS = {"start": "the planner did not start", "auth": "the seat login failed"}


def _say(reason: str) -> str:
    """Stored error text as one line for a card: the characters a person cannot see go first, so they cannot hide a
    secret from the cleaner; then it is cleaned like every other agent text, joined to one line and capped."""
    if reason in _START_WORDS:
        return _START_WORDS[reason]
    reason = "".join(c for c in reason if c.isspace() or not unseen(c))  # a line break stays: split() joins it later
    reason = safe_text(reason, secrets=True)
    return " ".join(reason.split())[:200]


def run_failure(conn: sqlite3.Connection, pid: str, run_id: str | None) -> str | None:
    """Why this run failed, one short cleaned line; None when it did not fail or nothing is known."""
    row = conn.execute("SELECT status, exit_reason FROM run WHERE project_id = ? AND id = ?", (pid, run_id)).fetchone()
    if not row or row["status"] != "failed":
        return None
    reason = row["exit_reason"]
    last = conn.execute("SELECT payload FROM run_event WHERE project_id = ? AND run_id = ? AND kind = 'error'"
                        " ORDER BY seq DESC LIMIT 1", (pid, run_id)).fetchone()
    if last:
        reason = json.loads(last["payload"]).get("message") or reason
    return (_say(reason).rstrip(".") if reason else "") or None


def _failed_planning(conn: sqlite3.Connection, pid: str) -> str | None:
    """The last planner run failed and no plan came of it: one short line for the card that offers the start again.
    The reason is the run's last error event (scrubbed where it was written), else its exit reason; it is cleaned here."""
    row = conn.execute("SELECT r.id, r.status, r.exit_reason FROM run r JOIN agent a ON a.id = r.agent_id"
                       " WHERE r.project_id = ? AND a.role_id = 'planner' ORDER BY r.rowid DESC LIMIT 1",
                       (pid,)).fetchone()
    if not row or row["status"] != "failed":
        return None
    said = run_failure(conn, pid, row["id"])
    return f"Planning failed: {said}. Start planning to try again." if said \
        else "Planning failed. Start planning to try again."


def _wish_held(conn: sqlite3.Connection, pid: str) -> bool:
    """A wish the person wrote on the start page and no planning has taken yet. The first planning card shows it (the
    UI lists the notes of the '/attach' page that are not taken); the planner needs that brief before a direction."""
    return conn.execute("SELECT 1 FROM feedback_note WHERE project_id = ? AND page = '/attach'"
                        " AND taken_at IS NULL AND deleted_at IS NULL", (pid,)).fetchone() is not None


def _reading_signed(conn: sqlite3.Connection, repo_path: str) -> bool:
    """The person signed what the lead read about this repo. Home offers "Where next?" to a signed project only: the
    card says the lead proposes directions from what it read, and a skipped reading has nothing signed to propose."""
    return conn.execute("SELECT 1 FROM attach WHERE repo_path = ? AND state = 'signed'",
                        (repo_path,)).fetchone() is not None


def compute(conn: sqlite3.Connection, project_id: str, mgr=None, *, merge_on_github: bool = False) -> dict:
    p = dict(conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone())
    pid, phase = project_id, p["current_phase"]
    phases = [{"id": r["id"], "name": r["name"], "fun": FUN.get(r["id"], r["name"]), "status": _phase_status(r["status"]),
               "progress": _progress(conn, p, r["id"])}
              for r in conn.execute("SELECT * FROM phase WHERE project_id = ? ORDER BY position", (pid,))]
    progress = next((x["progress"] for x in phases if x["id"] == phase), {"done": 0, "total": 0, "label": ""})

    from moshpit.lead import give_up_line  # not at import time: lead imports the flow

    open_ap = [dict(r) | {"payload": json.loads(r["payload"] or "{}")} for r in conn.execute(
        "SELECT * FROM approval WHERE project_id = ? AND status = 'open' AND mode = 'human' ORDER BY rowid", (pid,))]
    role_of = {r["id"]: r["role_id"] for r in conn.execute("SELECT id, role_id FROM agent WHERE project_id = ?", (pid,))}
    stale = mgr.stale_agents(conn, pid) if mgr is not None else set()
    queued_entries = [e for e in mgr.queue if e.project_id == pid] if mgr is not None else []
    queued_agents = {e.agent_id for e in queued_entries}  # a queued run's agent row says "starting": the queue entry counts it, the row must not
    running = sum(r["id"] not in stale and r["id"] not in queued_agents for r in conn.execute(
        "SELECT id FROM agent WHERE project_id = ? AND status IN ('starting', 'running')", (pid,)))
    queued = len(queued_entries)
    flow = getattr(mgr, "flow", None) if mgr is not None else None
    checking = sorted((t, k) for (p_, t), k in dict(getattr(flow, "checking", None) or {}).items() if p_ == pid)
    busy = running + queued + len(checking)  # moshpit running tests or a merge check is work in progress
    st = discovery.state(conn, p)
    versions = design.current_version(conn, pid)

    invariant = ({s["id"] for s in stall.find(conn, pid, stall.covered(conn, pid, mgr, flow),
                                              review=bool(getattr(flow, "auto_review", True)))
                  if s["kind"] != stall.SEND_BACK}  # moshpit makes that move by itself
                 if mgr is not None else set())
    stuck_or_stalled = stalled(conn, pid, busy, invariant)
    no_seat = seat.holds(conn, pid)
    if no_seat:  # a start parked for the seat waits for the operator: it is not stalled
        parked = {r["task_id"] for r in conn.execute("SELECT task_id FROM start_queue WHERE project_id = ?", (pid,))}
        stuck_or_stalled = [s for s in stuck_or_stalled if s["status"] == "stuck" or s["id"] not in parked]
    planner = stall.planner_has_specs(conn, pid, mgr)
    drafts = [] if planner else stall.draft_specs(conn, pid)
    leads = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM agent WHERE project_id = ? AND role_id = ?",
                                                        (pid, p["lead_role"]))}
    if mgr is None:
        lead_on = sum(s in ("starting", "running") for s in leads.values())
    else:
        busy_leads = set(leads) & mgr.busy_agents(pid)
        lead_on = len(busy_leads & stall.working(mgr, pid)) if busy_leads else 0

    def act(kind, title, detail, screen, primary, count=None, waiting_on="you", do=None, on_break=False):
        """`do`: what the card's button does itself (the page knows: plan, plan_more, dispatch, sync, spec_gate).
        `on_break`: the wait is a pause — nothing runs and the project goes on by itself; the home page's small line
        above the heading says "On a break"."""
        if screen == "home":  # the card is shown on home: a button to it goes nowhere, so it has one only to `do`
            screen, primary = None, primary if do else None
        a = {"kind": kind, "title": title, "detail": detail, "screen": screen, "primary": primary}
        if do:
            a["do"] = do
        if count is not None:
            a["count"] = count
        if on_break:
            a["on_break"] = True
        return a, waiting_on

    # the autonomous flow: who has the step, and why when nobody has
    auto = autopilot.AUTOPILOT and p["autonomy"] == "autonomous"

    def goes_on(screen):
        return act("wait", "moshpit goes on", "It takes the next step by itself.", screen, "Open", waiting_on="agents")

    def moshpits(step, role, screen):
        """The step is moshpit's: it goes on, or says why it does not."""
        why = autopilot.held(conn, pid, step) or (mgr and mgr.flow and mgr.flow.step_error.get(pid))
        if not why and mgr and mgr.role_busy(pid, role, or_idle=True) and not mgr.role_busy(pid, role):
            why = f"The {role} waits for a message."
        question = autopilot.open_question(conn, pid, role)
        if question and question[0] == "lead" and why == question[1]:
            return act("wait", "The lead is deciding", why, screen, "Open", waiting_on="agents")
        return act("stuck", "moshpit waits for you", why, screen, "Open") if why else goes_on(screen)

    def planned():
        if auto:  # as the autonomous flow counts it: a roadmap without a task is no plan
            return autopilot.planned(conn, pid)
        return conn.execute("SELECT 1 FROM roadmap_item WHERE project_id = ? UNION ALL"
                            " SELECT 1 FROM task WHERE project_id = ? LIMIT 1", (pid, pid)).fetchone() is not None

    def pick():
        if no_seat:  # first: whatever else the person decides, no agent can act on it
            return act("accept_command", "Agents are waiting for you to accept the seat owner", no_seat, "home", "Open")
        # An agent stopped mid-work on a tool or stuck gate comes first: a planner once waited 55 minutes on a
        # read command while the card said "check 22 passes".
        blocking = [a for a in open_ap if a["gate"] == "risky"
                    or (a["gate"] == "stuck" and not routing.is_crew_question(a["gate"], a["payload"]))]
        if blocking:
            a = blocking[0]
            who = role_of.get(a["agent_id"]) or "An agent"
            mins = max(0, int((_now() - _ts(a["created_at"])) // 60))
            return act("unblock", f"{who.capitalize()} is waiting for you",
                       f"{a['title']}. Waiting {mins} min." + (f" {len(blocking) - 1} more agent gate(s) open."
                                                               if len(blocking) > 1 else ""),
                       "approvals", "Decide", len(blocking))
        gates = [a for a in open_ap if a["gate"] == "phase"]
        if gates:
            g = gates[0]
            screen = "design" if g["payload"].get("phase_id") == "design" else "discovery"
            title = discovery.GATE_TITLE if screen == "discovery" else "Approve the design"
            why = g["payload"].get("lead_rounds") and g["payload"].get("human_reason")  # the lead's rejects made it yours
            return act("sign", title, g["title"] + " is waiting for your decision" + (f": {why}." if why else "."),
                       screen, "Review", 1)
        # business questions and proposals are answered in the inbox; the Approvals screen lists neither
        asked = sorted((a for a in open_ap if a["gate"] == "question"), key=lambda a: not a["payload"].get("blocking"))

        def answer_in_inbox():
            roles = {role_of.get(a["agent_id"]) for a in asked}
            who = roles.pop() if len(roles) == 1 and None not in roles else "agent"
            text = asked[0]["payload"].get("question") or asked[0]["title"]
            return act("answer", f"Answer {_plural(len(asked), f'{who} question', f'{who} questions')}",
                       str(text)[:300], "inbox", "Answer", len(asked))

        # A blocking question stops the run that asked it, and it is in the inbox, not on the Open questions list.
        # It comes before an agent question the asker goes on with, so that the card opens where the question that
        # holds the work is.
        if asked and asked[0]["payload"].get("blocking"):
            return answer_in_inbox()
        qs = [a for a in open_ap if a["gate"] == "stuck" and routing.is_crew_question(a["gate"], a["payload"])]
        if qs:
            roles = {role_of.get(a["agent_id"]) for a in qs}
            who = roles.pop() if len(roles) == 1 and None not in roles else "agent"
            crew_line = "The crew is waiting for your answer."
            if all(a["payload"].get("number") for a in qs):  # from ask_batch: no run waits for one of these
                crew_line = (f"The crew goes on with its suggested {'answer' if len(qs) == 1 else 'answers'}. An answer you "
                             "give later is kept as a decision and changes no finished work by itself.")
            return act("answer", f"Answer {_plural(len(qs), f'{who} question', f'{who} questions')}",
                       crew_line, "questions", "Answer", len(qs))
        rest = [a for a in open_ap if a not in qs and a["gate"] not in ("question", "proposal")]
        if asked and not rest:
            return answer_in_inbox()
        if rest:
            return act("approve", f"Check {_plural(len(rest), 'backstage pass', 'backstage passes')}",
                       "Approvals are waiting for your decision.", "approvals", "Check", len(rest))
        proposals = [a for a in open_ap if a["gate"] == "proposal"]
        if proposals and proposals[0]["payload"].get("milestone_round") and (signing := rounds.open_round(conn, pid)):
            return act("approve", f"Sign the change for {signing['milestone_id']}", proposals[0]["title"], "round",
                       "Review", len(proposals))
        if proposals:
            return act("approve", f"Decide {_plural(len(proposals), 'proposal', 'proposals')}",
                       proposals[0]["title"], "inbox", "Decide", len(proposals))
        held_up = acceptance.person_needed(conn, p)

        def scenarios_card(h: dict):
            a, w = act("stuck", h["title"], h["detail"], "home", "Open")
            return a | {k: h[k] for k in ("retry_item", "retry_task", "waive_item") if k in h}, w

        if held_up and held_up["merge_waits"]:  # before the other work: until a task is built it comes after it
            return scenarios_card(held_up)
        if (gave_up := give_up_line(conn, pid, mgr)) and conn.execute(  # what waits for the lead is not decided
                "SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND mode = 'lead'", (pid,)).fetchone():
            return act("stuck", "The lead stopped. Start the lead.", gave_up, "home", "Open")
        if auto:
            screen = "home" if phase == "build" else phase
            out = phase == "build" and autopilot.specs_rejected_out(conn, pid)
            unchanged = (autopilot.unchanged_gave_up(conn, pid) or "") if phase == "build" else ""
            back = approvals.sent_back_notes(conn, pid) if out or unchanged else []
            if not busy and (out or unchanged and back) and stall.draft_specs(conn, pid):
                if out:
                    _, _, item, why = approvals.lead_spec_rounds(conn, pid)
                    said = f"The lead sent the spec of {item} back {autopilot.SPEC_ROUNDS} times."
                else:
                    item, why = back[0]
                    said = f"{unchanged[:1].upper()}{unchanged[1:]}."
                a, w = act("stuck", "moshpit stopped trying", f"{said} The last reason for {item}: {why or 'none'}. Still sent "
                           f"back: {', '.join(i for i, _ in back)}. A person decides now. Start planning: the planner gets the reasons.", "home", "Start planning")
                a["item"], a["replan"] = item, True
                return a, w
            # Build stays after its planning step: once there is work, the card is about the work again
            not_yet = phase == "discovery" and st["stage"] == "ready" and (st.get("verdict") or {}).get("best") is False
            # after a "not yet" the send-back card below says it, in the lead's words
            if not not_yet and (why := _gave_up(conn, pid, phase)) and not (phase == "build" and planned()):
                a, w = act("stuck", "moshpit stopped trying", why, screen, "Open")
                if phase == "build":  # planning has no screen with a start of its own: the card carries the button
                    a["replan"] = True
                return a, w
            # a phase gate still open here is the lead's: the person's were handled above
            if conn.execute("SELECT 1 FROM approval WHERE project_id = ? AND status = 'open' AND gate = 'phase'"
                            " AND json_extract(payload, '$.phase_id') = ?", (pid, phase)).fetchone():
                return act("wait", "The lead is deciding", "You will see a card here if it needs you.", screen, "Open",
                           waiting_on="agents")
        if phase == "discovery" and st["stage"] == "ready" and (st.get("verdict") or {}).get("best") is False:
            stopped = also = ""
            if auto and _gave_up(conn, pid, phase):
                stopped = "moshpit stopped and waits for you. "
                try:
                    gaps = autopilot.lacking(conn, p)
                except GateError as e:  # a broken estimate file
                    gaps = [e.message]
                also = f"Also: {'; '.join(gaps)}. " if gaps else ""
            return act("send_back", "Send Discovery back to fix",
                       f"{stopped}The lead says not yet: {st['verdict'].get('summary', '')[:300]} "
                       f"{also}Send it back with a note, or sign anyway.",
                       "discovery", "Review", 0)
        if phase == "discovery" and st["stage"] == "ready":
            return act("sign", discovery.GATE_TITLE, "Discovery is ready. Read the documents and the estimate, then sign.", "discovery", "Sign", 0)
        if phase == "discovery" and st["stage"] == "not_started":
            return act("start", "Tell the analyst what you want to build",
                       "The analyst and the architect start when you send the first message.", "discovery", "Start")
        if phase == "design" and not busy:
            if auto and _design_is_moshpits(conn, pid, versions):
                return moshpits("design", "designer", "design")
            if versions and design.read_screens(p["repo_path"], versions):
                return act("review_design", f"Review design v{versions}", "Pin comments, ask for changes or approve.",
                           "design", "Review")
            if versions and mgr and mgr.role_busy(pid, "designer"):  # a usage limit or a question: it goes on
                return act("wait", "The designer is waiting", "It goes on after its usage limit or the answer.",
                           "runs", "Look", waiting_on="agents")
            if versions and mgr and mgr.role_busy(pid, "designer", or_idle=True):  # a start would be refused
                return act("idle", "The designer saved no screen", "Send it a message, or stop its run and start again.",
                           "runs", "Look")
            return act("start_design", "Start the design", "The designer's last run saved no screen." if versions
                       else "The designer makes the first mockups.", "design", "Start")
        # a wish wins: the planner needs the brief first. Only with no wish held does the person choose what
        # moshpit works on next on the "Where next?" page
        if phase == "build" and not busy and not auto and not planned() and not rounds.open_round(conn, pid) \
                and _reading_signed(conn, p["repo_path"]) and not _wish_held(conn, pid):
            # the person chooses what moshpit works on next on the "Where next?" page: a project whose built code is
            # signed, with no round, no plan and nothing running, takes that page as its next step
            return act("where_next", "Where next?",
                       "The lead proposes directions from what it read. You pick, and nothing is built until you do.",
                       "where-next", "Open")
        setup = buildstart.setup_text(conn, pid)
        unrun = acceptance.command_wait(conn, p) if not setup and phase == "build" else None
        setup = setup or unrun
        # a stuck task already carries the same words
        if setup and not stuck_or_stalled:
            if not busy and not auto and not planned() and commands.WHERE not in setup:
                # nothing to accept yet, and the planner needs no test command: its start is the way on
                a, w = act("setup", "Start with your wish", setup, "home", "Start planning", do="plan")
                if line := _failed_planning(conn, pid):  # the card says too when the last planner run failed
                    a["detail"] = f"{a['detail']} {line}"
            else:
                # a command that waits for its acceptance is named in the words, and the page shows it
                a, w = act("setup", "Build cannot check its work yet", setup, "home", "Sync the project",
                           do=None if commands.WHERE in setup else "sync")
            # a person who cannot give the command may let an item merge without its check
            if unrun and (items := acceptance.items_to_check(conn, pid)):  # read again: the last task may have ended
                a["waive_item"] = items[0]
            return a, w
        if phase == "build" and not busy and not planned():
            if auto:
                return moshpits("planning", "planner", "home")
            return act("plan", "Start planning",
                       _failed_planning(conn, pid) or "The planner turns the brief and the design into a roadmap.",
                       "home", "Start planning", do="plan")
        if planner == "note" and phase == "build" and not busy:
            return act("stuck", "The planner has not taken your note",
                       "A note or a rejected spec waits for the planner. Start it and it gets the note.", "home",
                       "Start planning", do="plan")
        if drafts:  # a draft spec holds tasks back and nothing asks a person to approve it
            d = max(drafts, key=lambda x: x["blocked"])
            a, w = act("draft_spec", f"Spec {d['item']} is a draft and blocks {_plural(d['blocked'], 'task', 'tasks')}",
                       f"{d['title']}. No approval is open for it. Read it, then approve it or send it back."
                       + (f" {len(drafts) - 1} more draft spec(s) block tasks." if len(drafts) > 1 else ""),
                       "spec-review", "Review spec", d["blocked"], do="spec_gate")
            a["item"] = d["item"]
            return a, w
        if not busy and planned() and (open_ := [x for x in replan.for_answers(conn, pid) if x["state"] == replan.ENDED]):
            a, w = act("stuck", "The plan does not follow your answer", f"The planner wrote no plan after your answer to "
                       f"{', '.join(x['approval'] for x in open_)}. The tasks of {', '.join(sorted({i for x in open_ for i in x['items']}))}"
                       " wait. Start planning: the planner gets the answer again.", "home", "Start planning")
            a["replan"] = True
            return a, w
        if mgr and (again := [x for x in replan.for_answers(conn, pid)
                              if x["state"] == replan.AT_WORK and x["again"]]) and mgr.role_busy(pid, "planner"):
            return act("wait", "A planner is changing the plan after your answer",
                       f"The first planner wrote no plan after your answer to {', '.join(x['approval'] for x in again)}. "
                       "You will see a card here if the plan still does not follow it.", "home", "Open",
                       waiting_on="agents")
        at_work = mgr.active_task_ids(pid) if mgr is not None else set()
        for s in stuck_or_stalled:  # before the ready tasks: nothing else takes this one on
            if s["status"] == "stuck" and s["id"] not in at_work and retry.restartable(conn, pid, s["id"]):
                more_stuck = len(stuck_or_stalled) - 1
                a, w = act("stuck", f"{s['id']} {s['title']} is stuck",
                           f"No question is open for it and nothing is working on it ({s['hint']})."
                           + (f" {more_stuck} more task(s) are stalled." if more_stuck else ""), "runs", "Look", more_stuck + 1)
                a["restart_task"] = s["id"]
                return a, w
        ready_rows = [dict(r) for r in conn.execute("SELECT id, item_id, worktree_path FROM task WHERE project_id = ?"
                                                    " AND status = 'ready'", (pid,))]
        noted = stall.noted_items(conn, pid)
        free = [t for t in ready_rows if t["item_id"] not in noted and not plan.task_hold(conn, pid, t)
                and not replan.answer_hold(conn, pid, t["item_id"])]
        ready = len(free)
        no_setup = commands.refusal(conn, pid, "setup")
        held = sum(1 for t in free if not t["worktree_path"]) if no_setup else 0  # sending these would be refused
        if held:
            title = (f"{_plural(held, 'ready task is', 'ready tasks are')} waiting for you to accept the setup command"
                     if commands.waiting(conn, pid, "setup") else
                     f"{_plural(held, 'ready task', 'ready tasks')} cannot start: the setup command cannot run")
            others = f" {_plural(ready - held, 'other ready task', 'other ready tasks')} can start now." if ready > held else ""
            return act("accept_command", title, f"{no_setup}{others}", "home", "Open", held)
        by_itself = flow.dispatcher.sends(conn, pid) if ready and flow else []  # not the person's move
        if ready and not by_itself:
            return act("dispatch", f"Send {_plural(ready, 'ready task', 'ready tasks')} to the crew",
                       "Ready tasks have no agent yet.", "home", "Send", ready, do="dispatch")
        human = plan.waiting_for_human(conn, pid)
        if human:  # the next step is a person's (a measurement), and work waits for it
            h = human[0]
            a, w = act("human_done", f"{h['id']} waits for a human",
                       f"{h['title']}. Do it, then mark it done with the result or a written waiver.", "home", "Mark done")
            a["item"] = h["id"]
            return a, w
        lacking = conn.execute("SELECT q.task_id AS task, q.role FROM start_queue q WHERE q.project_id = ? AND NOT EXISTS (SELECT 1"
                               " FROM agent a WHERE a.project_id = q.project_id AND a.role_id = q.role AND a.def_status ="
                               " 'active') ORDER BY q.queued_at, q.rowid", (pid,)).fetchall()
        if lacking:  # the start waits for an agent that only a person can add
            who = lacking[0]
            return act("no_agent", f"{who['task'].removeprefix('item:')} waits for a {who['role']}",
                       f"The project has no active agent with the role {who['role']}. Add one, and it starts by itself.",
                       "crew", "Add an agent", len(lacking))
        if stuck_or_stalled:  # never "nothing for you" while the Stalled panel lists a task
            s = stuck_or_stalled[0]
            more = f" {len(stuck_or_stalled) - 1} more task(s) are stalled." if len(stuck_or_stalled) > 1 else ""
            a, w = act("stuck", f"{s['id']} {s['title']} is {'stuck' if s['status'] == 'stuck' else 'stalled'}",
                       f"{s['hint']}{more}", "runs", "Look", len(stuck_or_stalled))
            if retry.review_step_stuck(conn, pid, s["id"]):  # only the review step's cause has a retry
                a["retry_task"] = s["id"]
                if offer := waiver.offered(conn, p, s["id"]):
                    a["waivable"] = offer
            return a, w
        if held_up:
            return scenarios_card(held_up)
        if p["autonomy"] == "autonomous" and (n := conn.execute(
                "SELECT COUNT(*) FROM approval WHERE project_id = ? AND status = 'open' AND gate = 'spec' AND"
                " mode = 'lead'", (pid,)).fetchone()[0]):
            return act("wait", f"The lead is deciding {_plural(n, 'spec', 'specs')}",
                       "You will see a card here if it needs you.", "home", "Open", n, "agents")
        waiting = conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = ? AND status = 'open' AND mode = 'lead'",
                               (pid,)).fetchone()[0]
        # nothing else is at work: never "All quiet" over an open approval. With no lead, an open task names its own wait
        if waiting and busy <= lead_on and (lead_on or not _open_task(conn, p)):
            if lead_on:
                return act("wait", "The lead is deciding", "You will see a card here if it needs you.", "approvals",
                           "Open", waiting, "agents")
            return act("lead_waits", f"{_plural(waiting, 'approval waits', 'approvals wait')} for the lead",
                       "The lead is not working on it now. Take a pass over in Approvals to decide it yourself.", "approvals",
                       "Open", waiting)
        if round_ := rounds.open_round(conn, pid):
            role = "planner" if round_["status"] == "plan" else "analyst" if round_["delivers"] is None else "architect"
            if round_["status"] in ("questions", "plan") and mgr:
                if rounds.at_work(conn, mgr, pid, round_, role):
                    return act("wait", f"The crew is preparing {round_['milestone_id']}",
                               "It is being planned." if round_["status"] == "plan" else
                               "The crew works out what it changes; you sign that before it is planned.", "round", "Open",
                               waiting_on="agents")
                if round_[f"{role}_run"]:  # "" is a start under way, None none tried yet
                    return act("stuck", f"The {role} of {round_['milestone_id']} stopped",
                               "Start it again on the milestone's page.", "round", "Open")
        if round_ and round_["status"] == "design" and not (mgr and mgr.role_busy(pid, "designer")):
            return act("review_design", f"Design the screens of {round_['milestone_id']}",
                       "The change is signed and its screens change.", "design", "Open")
        if by_itself and not busy:  # about to start, or waiting for something that ends without a person
            return act("wait", f"moshpit sends {_plural(len(by_itself), 'ready task', 'ready tasks')} to the crew",
                       by_itself[0]["reason"] or "You will see a card here when the crew needs you.", "home", "Open",
                       len(by_itself), "agents")
        if checking and not running:
            return act("wait", "Nothing for you. moshpit is running " + ", ".join(f"the {k} for {t}" for t, k in checking)
                       + ".", "You will see a card here when the crew needs you.", "home", "Open", len(checking), "agents")
        if queued and not running and not checking:  # every queued run waits for the usage limit: the card says so and when it goes on
            limit = p["queue_at"]
            paused = conn.execute("SELECT 1 FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL",
                                  (pid,)).fetchone()
            if paused:  # the dispatcher waits for a person to resume it, not for the limit
                return act("wait", "Dispatcher is paused.", "Resume the dispatcher to let the queue go on.",
                           "home", "Open", queued, "you")
            if all(mgr.seat_paused(e.seat_key) or mgr.utilization(e.seat_key) >= limit for e in queued_entries):
                # the run goes on at the latest reset of the windows over the limit of its seat (and the pause of the
                # seat, if it is paused): the earliest of those across the seats of the queue
                times = []
                for entry in queued_entries:
                    seat = mgr.seats.get(entry.seat_key, {})
                    later = [w["resets_at"] for w in seat.get("windows", {}).values()
                             if w.get("utilization") is not None and w["utilization"] >= limit
                             and w.get("resets_at") and w["resets_at"] > _now()]
                    if mgr.seat_paused(entry.seat_key):
                        later.append(seat["paused_until"])
                    if later:
                        times.append(max(later))
                detail = ("Goes on by itself on " + _day_time(min(times)) + ".") if times \
                    else "Goes on by itself when the usage limit resets."
                return act("wait", "Waiting for the usage limit", detail, "home", "Open", queued, "agents",
                           on_break=True)
            # queued but the limit does not hold it: a stale reading, a full cap or the wake has not come yet —
            # the dispatcher lets the queue go on by itself, there is no date to promise
            return act("wait", "Waiting to start", "It starts by itself as soon as there is room.",
                       "home", "Open", queued, "agents", on_break=True)
        if running:
            return act("wait", f"Nothing for you. {_plural(running, 'agent is', 'agents are')} on it.",
                       "You will see a card here when the crew needs you.", "home", "Open", running, "agents")
        if phase == "discovery" and st["stage"] in ("working", "challenge", "verdict"):
            # supervised now, after the lead's last reject: the crew got no note
            if autopilot.rejected_out(conn, pid) and (why := _gave_up(conn, pid, phase)):
                return act("stuck", "moshpit stopped trying", why, "discovery", "Open")
            if st["stage"] == "verdict" and (gave_up := give_up_line(conn, pid, mgr)):
                return act("stuck", "The lead stopped. Start the lead.", gave_up, "home", "Open")
            n = discovery_next.for_project(conn, p, mgr)
            if n["actor"] == "human":
                return act("idle", n["text"], "Open the Discovery screen to send it back or sign.", "discovery", "Open")
            return act("wait", n["text"], "You will see a card here when the crew needs you.", "discovery", "Open",
                       waiting_on="agents")
        if gave_up := give_up_line(conn, pid, mgr):
            return act("stuck", "The lead stopped. Start the lead.", gave_up, "home", "Open")
        if stale:  # never "All quiet" while a run waits for a stop
            agent = sorted(stale)[0]
            return act("stuck", f"{agent}'s run has no process. Stop it.", "It shows as running. Stop it on its run page.",
                       "runs", "Look", len(stale))
        if task := _open_task(conn, p):
            title, detail, who = task
            return act("wait", title, detail, "runs", "Look", waiting_on=who)
        title, detail = "All quiet. Add work or start the next milestone.", "Nothing is running and nothing is open."
        if phase == "build":  # the planner is how work is added
            if built := done.summary(conn, p):
                finished.update(built)
                n = len(built["tasks"])
                title, detail = f"Built: {n} of {n} {'task is' if n == 1 else 'tasks are'} done", ""
            milestones = plan.get_roadmap(conn, pid)["milestones"]
            if not rounds.open_round(conn, pid) and (later := future.kept(conn, pid, [m["id"] for m in milestones])):
                mid, name = later[0]["id"], later[0]["name"]
                last = next((m["id"] for m in reversed(milestones) if m["status"] == "done"), None)
                a, w = act("idle", f"{last} is done. What is next?" if last else "What is next?",
                           f"{mid} {name} is next on the roadmap. Starting it asks you only about that change.",
                           "home", f"Start {mid}", do="start_milestone")
                a["item"] = mid
                return a, w
            return act("idle", title, detail, "home", "Plan more work", do="plan_more")
        return act("idle", title, detail, phase if phase in ("discovery", "design") else "roadmap", "Open")

    finished: dict = {}  # filled when the card says that all is built
    action, waiting_on = pick()
    return {"phase": phase, "phases": phases, "progress": progress, "action": action, "waiting_on": waiting_on,
            "done": finished or None,
            "stalled": stuck_or_stalled, "not_pushed": [*forge_flow.waiting(conn, dict(p)), *review_post.not_posted(conn, pid),
                                                         *github_main.on_page(conn, dict(p))],
            "merge_waits": [*plan_run.on_page(conn, dict(p)), *github_wait.on_page(conn, dict(p))] if merge_on_github else [],
            "pr_note": forge_flow.supervised_note(conn, p),
            "unchecked": acceptance.unchecked(conn, p)}
