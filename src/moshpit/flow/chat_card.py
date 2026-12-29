"""A card of the chat: the lead asks to change the roadmap or the brief, moshpit checks it and keeps it as a proposal
that only a person decides. The card is made by `chat_change` from moshpit's own data. The lead makes one with
moshpit_chat_propose."""

import sqlite3
from typing import cast

from moshpit import db
from moshpit.events import EventBus
from moshpit.flow import chat_change, discovery
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths

MAX_TITLE = 200
MAX_FIELD = 2000


def _field(name: str, value: str, limit: int = MAX_FIELD) -> str:
    if not value.strip() or len(value) > limit:
        raise GateError(422, "BAD_CHANGE", f"{name} must be a text of 1 to {limit} characters")
    return scrub_paths(value.strip())


def _summary(card: dict) -> str:
    """The card in lines of text, for the places that show a proposal as text."""
    lines = [f"{ln['kind']}: {ln['item'] or ln['title']} in {m['id']}" + (f", {ln['title']}" if ln["item"] else "")
             + f" ({ln['note']})" for m in card["milestones"] for ln in m["lines"]]
    return "\n".join(lines + [f"new text: {b['title']}" for b in card["brief"]])


def propose(conn: sqlite3.Connection, bus: EventBus | None, project: dict, *, agent_id: str, run_id: str | None,
            message_id: str, title: str, why: str, cost: str, risk: str, changes: object, brief: object) -> dict:
    """Put a card for one message of the person. Returns the open approval."""
    pid = project["id"]
    title = _field("title", " ".join(title.split()), MAX_TITLE)
    why, cost, risk = _field("why", why), _field("cost", cost), _field("risk", risk)
    # a comparison of long texts takes a moment: not while other writers wait
    compared = chat_change.brief_part(project, brief) if isinstance(brief, dict) else None
    db.begin_write(conn)  # the checks and the new gate are one step
    if conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0] != "build":
        raise GateError(409, "WRONG_PHASE", "a card changes the plan, and there is no plan to change before Build")
    if not conn.execute("SELECT 1 FROM chat_message WHERE id = ? AND project_id = ? AND who = 'person'",
                        (message_id, pid)).fetchone():
        raise GateError(404, "NOT_FOUND", f"no chat message {message_id} of the person in this project")
    if other := conn.execute("SELECT id FROM approval WHERE project_id = ? AND gate = 'proposal' AND status = 'open'"
                             " AND json_extract(payload, '$.chat') = ?", (pid, message_id)).fetchone():
        raise GateError(409, "DUPLICATE_GATE", f"{other['id']} is the card for this message; wait for its decision")
    card = chat_change.card(conn, project, changes, brief, compared)
    if any(c["kind"] == "moved" for c in card["changes"]):
        raise GateError(422, "BAD_CHANGE", "a card cannot move an item yet: leave the move out")
    seen = discovery.print_of({b["section"]: b["was"] for b in card["brief"]})
    res = approvals.raise_gate(conn, bus, pid, "proposal", f"Change: {title}"[:200], agent_id=agent_id, run_id=run_id,
                               payload={"kind": "change", "title": title, "why": why, "effect_cost": cost,
                                        "effect_risk": risk, "changes": _summary(card), "chat": message_id,
                                        "card": card, "seen": seen})
    return cast(dict, res.approval)  # no gate rule changes who decides a proposal
