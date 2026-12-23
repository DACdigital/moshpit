"""Who acts next in Discovery, and the table of what each stage accepts.

One table, `ACCEPTS`, says in which stages each tool or button works. The tool guards in flow/service.py
ask `accepts()`, and `next_actor` reads the same table to say whether the named actor can act now, so the line
on the stage, the Your move card and the agent texts cannot say something the guards refuse.
`next_actor` is pure: no database, no clock. `for_project` gathers its inputs, for every view alike.
"""

import sqlite3

from moshpit.flow import discovery

STAGES = ("not_started", "working", "challenge", "verdict", "ready")
_ANY = STAGES
_STARTED = STAGES[1:]

# tool or button -> the stages where it is accepted
ACCEPTS: dict[str, tuple[str, ...]] = {
    "message": _ANY,                     # the human writes in the Discovery chat
    "discovery_ready": _ANY,             # analyst and architect mark a document ready
    "challenge_write": ("challenge", "verdict", "ready"),
    "verdict_write": ("verdict",),       # the lead
    "send_back": _STARTED,               # the human
    "sign": _ANY,                        # the human raises the gate
    "decide_gate": _ANY,                 # the human decides an open gate
}
# who may use what
ACTIONS: dict[str, tuple[str, ...]] = {
    "human": ("message", "send_back", "sign", "decide_gate"),
    "analyst": ("discovery_ready", "challenge_write"),
    "architect": ("discovery_ready", "challenge_write"),
    "lead": ("verdict_write", "decide_gate"),
    "reviewer": ("decide_gate",),
    "auto": ("decide_gate",),
}
# the open Discovery gate: who decides it, by the gate's mode, and the words for it. "you" only for the human.
GATE_DECIDERS = {
    "human": "Waiting for you: approve or reject the Discovery gate",
    "lead": "Lead deciding the Discovery gate",
    "reviewer": "Reviewer deciding the Discovery gate",
    "auto": "Moshpit deciding the Discovery gate by its rule",
}
ROLES = ("analyst", "architect")
# what the actor does at each stage, the tool or button that makes the next step
_STEP = {"not_started": "message", "working": "discovery_ready", "challenge": "challenge_write",
         "verdict": "verdict_write", "ready": "sign"}


def accepts(tool: str, stage: str) -> bool:
    return stage in ACCEPTS[tool]


def _can(actor: str, stage: str, tool: str | None = None) -> bool:
    tools = ACTIONS.get(actor, ())
    if tool is not None:
        return tool in tools and accepts(tool, stage)
    return any(accepts(t, stage) for t in tools)


def _out(actor: str, text: str, stage: str, tool: str | None = None) -> dict:
    return {"actor": actor, "text": text, "can_act": _can(actor, stage, tool)}


def _names(roles: list[str]) -> str:
    return " and ".join(roles).capitalize()


def live_now(mgr, pid: str) -> tuple[list[str], bool]:
    """The one source of who is live in Discovery, for every view: (Discovery roles with a started run, lead live).
    `mgr` is the run manager; without one nobody is live."""
    if mgr is None:
        return [], False
    started = {v.role_id for (p, _), v in mgr.live.items() if p == pid and v.handle}
    return [r for r in ROLES if r in started], bool(mgr.lead_runs(pid))


def next_actor(state: dict, live_roles, lead_live: bool, gate_open: bool, phase: str = "discovery", *,
               signed: bool = True, gate_decider: str = "human", fix_round: int = 0,
               lost: frozenset[str] = frozenset()) -> dict:
    """{actor, text, can_act}. `state` is discovery.state(); `live_roles` the Discovery roles with a live run.
    Past the Discovery phase nobody acts: the actor is "signed" when an approved Discovery gate exists (`signed`),
    else "nobody". `gate_decider` is the mode of the open gate: who decides it (see GATE_DECIDERS)."""
    stage = state["stage"]
    if phase != "discovery":
        if signed:
            return {"actor": "signed", "text": "Signed. Discovery is done", "can_act": False}
        return {"actor": "nobody", "text": "Nobody acts: the project moved past Discovery without a signature",
                "can_act": False}
    live = set(live_roles)
    if gate_open:
        if gate_decider not in GATE_DECIDERS:  # a mode this table does not know: say so, never "you"
            return {"actor": "unknown", "text": "The Discovery gate has a decider moshpit does not know", "can_act": False}
        return _out(gate_decider, GATE_DECIDERS[gate_decider], stage, "decide_gate")
    if stage == "not_started":
        return _out("human", "Waiting for you: tell the analyst what you want to build", stage, "message")
    if stage == "ready":
        return _out("human", "Waiting for you: Send back or Sign", stage, "sign")
    out = _working(state, live, lead_live, lost)
    if fix_round:
        out["text"] = f"Fix round {fix_round}: {out['text']}"
    return out


def _working(state: dict, live: set, lead_live: bool, lost: frozenset[str]) -> dict:
    """The line in the stages where an agent is expected to act: working, challenge and verdict."""
    stage = state["stage"]
    if stage == "verdict":
        if state.get("lead_silent"):
            return _out("human", "Lead did not answer. Waiting for you: Send back or Sign", stage, "send_back")
        return _out("lead", "Lead judging" if lead_live else "Lead starting", stage, "verdict_write")
    flag = {"working": ("ba_ready", "architect_ready"), "challenge": ("ba_challenged", "architect_challenged")}[stage]
    verb = "working" if stage == "working" else "challenging"
    todo = [r for r, k in zip(ROLES, flag, strict=True) if not state[k]]
    if not todo:  # both flags set but the stage did not move: a crash between the two writes
        return _out("human", "Stuck: both agents are done but the stage did not move. Waiting for you: Send back or Sign",
                    stage, "send_back")
    unsent = [r for r in todo if r in lost and stage == "working"]
    if unsent:
        return _out("human", f"Stuck: the {_names(unsent).lower()} did not get the note. Waiting for you: Send back or Sign",
                    stage, "send_back")
    gone = [r for r in todo if r not in live]
    if gone:
        be = "are" if len(gone) > 1 else "is"
        return _out("human", f"Stuck: the {_names(gone).lower()} {be} not running. Waiting for you: Send back or Sign",
                    stage, "send_back")
    tool = _STEP[stage]
    return _out(todo[0] if len(todo) == 1 else "both", f"{_names(todo)} {verb}", stage, tool) | (
        {"can_act": all(_can(r, stage, tool) for r in todo)})


def signed_gate(conn: sqlite3.Connection, pid: str) -> dict | None:
    """Who signed Discovery and when: the approved Discovery phase gate, or None while there is none."""
    r = conn.execute("SELECT decided_by, decider_kind, decided_at FROM approval WHERE project_id = ? AND gate = 'phase'"
                     " AND status = 'approved' AND json_extract(payload, '$.phase_id') = 'discovery'"
                     " ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()
    return {"by": r["decided_by"], "kind": r["decider_kind"], "at": r["decided_at"]} if r else None


def for_project(conn: sqlite3.Connection, project: dict, mgr, assume_live: tuple[str, ...] = ()) -> dict:
    """next_actor for a project, with its inputs read here so that every view gives the same answer.
    `assume_live` names roles (and "lead") that the caller is about to start or message."""
    pid = project["id"]
    gate = conn.execute("SELECT mode FROM approval WHERE project_id = ? AND gate = 'phase' AND status = 'open'"
                        " AND json_extract(payload, '$.phase_id') = 'discovery' ORDER BY rowid LIMIT 1", (pid,)).fetchone()
    roles, lead_live = live_now(mgr, pid)
    live = [r for r in ROLES if r in assume_live or r in roles]
    st = discovery.state(conn, project)
    decider = gate["mode"] if gate is not None else "human"
    if st["stage"] != "not_started" and not discovery.ready_verdict(st):
        decider = "human"  # with no ready verdict no agent can sign, whatever an older gate says
    return next_actor(st, live, lead_live or "lead" in assume_live, gate is not None,
                      project["current_phase"], signed=signed_gate(conn, pid) is not None,
                      gate_decider=decider,
                      fix_round=discovery.fix_rounds(conn, pid), lost=frozenset(discovery.lost_notes(conn, pid)))
