"""Who acts next in Discovery, and the table of what each stage accepts.

One table, `ACCEPTS`, says in which stages each tool or button works. The tool guards in flow/service.py
ask `accepts()`, and `next_actor` reads the same table to say whether the named actor can act now, so the line
on the stage, the Your move card and the agent texts cannot say something the guards refuse.
Pure: no database, no clock.
"""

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
    "lead": ("verdict_write",),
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


def next_actor(state: dict, live_roles, lead_live: bool, gate_open: bool, phase: str = "discovery") -> dict:
    """{actor, text, can_act}. `state` is discovery.state(); `live_roles` the Discovery roles with a live run.
    Past the Discovery phase nobody acts: the actor is "signed", a value of its own."""
    stage = state["stage"]
    if phase != "discovery":
        return {"actor": "signed", "text": "Signed. Discovery is done", "can_act": False}
    live = set(live_roles)
    if gate_open:
        return _out("human", "Waiting for you: approve or reject the Discovery gate", stage, "decide_gate")
    if stage == "not_started":
        return _out("human", "Waiting for you: tell the analyst what you want to build", stage, "message")
    if stage == "ready":
        return _out("human", "Waiting for you: Send back or Sign", stage, "sign")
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
    gone = [r for r in todo if r not in live]
    if gone:
        be = "are" if len(gone) > 1 else "is"
        return _out("human", f"Stuck: the {_names(gone).lower()} {be} not running. Waiting for you: Send back or Sign",
                    stage, "send_back")
    tool = _STEP[stage]
    return _out(todo[0] if len(todo) == 1 else "both", f"{_names(todo)} {verb}", stage, tool) | (
        {"can_act": all(_can(r, stage, tool) for r in todo)})
