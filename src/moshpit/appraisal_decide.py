"""A person's decision on one proposal of a review: accept (perhaps with a changed text) or reject.

A proposal was written by a run that read agent text. Nothing of it takes effect without this decision, which only the
moshpit page can send. A text change is added to the present text and still waits at a `role` gate. A model change is
written to the agent's file at once (model_edit).
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import cast

from moshpit import audit, db, model_edit, prompt_edit
from moshpit.appraisal_report import KINDS, TEXT_KINDS
from moshpit.events import EventBus
from moshpit.flow import po
from moshpit.gates import approvals
from moshpit.gates.errors import GateError


def _hash(text: str) -> str:
    return hashlib.sha256(prompt_edit._lines(text).encode()).hexdigest()


def _model(c: sqlite3.Connection, pid: str, agent: str) -> str:
    """The model the agent's definition gives it: its own setting, else its role's. A hand-off's note in the row is
    not a choice, so it does not count."""
    row = c.execute("SELECT a.setup, r.model FROM agent a JOIN role r ON r.project_id = a.project_id AND r.id ="
                    " a.role_id WHERE a.project_id = ? AND a.id = ?", (pid, agent)).fetchone()
    return json.loads(row["setup"] or "{}").get("model") or row["model"]


def at_start(c: sqlite3.Connection, pid: str, agents: frozenset[str]) -> dict[str, dict[str, str]]:
    """What a proposal about these agents goes by, as it is when the review starts: the role of each agent, its model
    and the hash of each text that could change."""
    found: dict[str, str] = {}
    roles: dict[str, str] = {}
    models: dict[str, str] = {}
    for agent in agents:
        row = c.execute("SELECT a.prompt_additions, r.id, r.prompt FROM agent a JOIN role r ON r.project_id ="
                        " a.project_id AND r.id = a.role_id WHERE a.project_id = ? AND a.id = ?", (pid, agent)).fetchone()
        if row:
            found[f"agent:{agent}"] = _hash(row["prompt_additions"] or "")
            found[f"role:{row['id']}"] = _hash(row["prompt"] or "")
            roles[agent] = row["id"]
            models[agent] = _model(c, pid, agent)
    return {"texts": found, "roles": roles, "models": models}


def _role_gate(c: sqlite3.Connection, bus: EventBus, pid: str, p: sqlite3.Row, agent: sqlite3.Row, added: str,
               events: list) -> str:
    """Raise the gate for the present text with the added lines; returns the approval id."""
    seen = json.loads(p["evidence"])
    if p["kind"] == "role_text" and seen.get("roles", {}).get(p["agent"]) != agent["role_id"]:
        raise GateError(409, "ROLE_CHANGED", f"Agent {p['agent']} has another role than at the review, so nothing was "
                        "changed. Reject the proposal, or start a new review.")
    kind, oid = ("agent", p["agent"]) if p["kind"] == "agent_text" else ("role", agent["role_id"])
    present = agent["prompt_additions"] if kind == "agent" else c.execute(
        "SELECT prompt FROM role WHERE project_id = ? AND id = ?", (pid, oid)).fetchone()["prompt"]
    change = prompt_edit.proposal(c, pid, kind, oid, f"{present or ''}\n{added}", p["reason"])
    if seen.get("texts", {}).get(f"{kind}:{oid}") != _hash(change["before"]):
        raise GateError(409, "PROMPT_CHANGED", "The text changed since the review, so nothing was changed. Reject the "
                        "proposal, or start a new review.")
    got = approvals.raise_gate(c, bus, pid, "role", f"{p['appraisal_id']}: change the text of {kind} {oid}",
                               payload={"appraisal": p["appraisal_id"]}, prompt=change, defer=events)
    return cast(dict, got.approval)["id"]  # there is one: only the risky gate can be set to deny


def _task_mix(c: sqlite3.Connection, pid: str, agent: str, answer: str) -> None:
    project = prompt_edit._project(c, pid)
    po.add(c, dict(project), f"Which tasks should {agent} get?", answer, kind="proposal accepted", by="human")


def _checked_text(kind: str, text: str) -> str:
    """The text in use, typed or proposed: a prompt change checks the rest itself."""
    if where := prompt_edit._hidden(text):
        raise GateError(422, "BAD_PROMPT_TEXT", f"The text has a character nobody can see: {where}. Take it out.")
    text = prompt_edit._lines(text)
    if kind == "task_mix":
        text = " ".join(text.split())
        if why := prompt_edit._unshowable(text):
            raise GateError(422, "PROMPT_HAS_SECRET", f"{why} Take it out.")
    if not text or kind == "task_mix" and len(text) > KINDS[kind]:
        limit = f" of at most {KINDS[kind]} characters" if kind == "task_mix" else ""
        raise GateError(422, "BAD_PROMPT_TEXT", f"Write the text{limit}.")
    return text


def decide(c: sqlite3.Connection, bus: EventBus, pid: str, aid: str, section: str, item: int, accept: bool,
           text: str | None, actor: str, data_dir: Path | str | None) -> None:
    """Commits. One decision per proposal."""
    events: list = []
    db.begin_write(c)
    try:
        p = c.execute("SELECT p.*, a.evidence FROM appraisal_proposal p JOIN appraisal a ON a.project_id = p.project_id"
                      " AND a.id = p.appraisal_id WHERE p.project_id = ? AND p.appraisal_id = ? AND p.section = ? AND"
                      " p.item = ?", (pid, aid, section, item)).fetchone()
        if not p:
            raise GateError(404, "PROPOSAL_NOT_FOUND", f"review '{aid}' has no such proposal")
        if p["kind"] == "none":
            raise GateError(409, "NOTHING_TO_DECIDE", "This problem has no proposal to accept or reject.")
        if p["state"] != "open":
            raise GateError(409, "PROPOSAL_DECIDED", f"This proposal is already {p['state']}.")
        approval, applied = None, None
        if accept:
            agent = c.execute("SELECT role_id, prompt_additions, def_status FROM agent WHERE project_id = ? AND id = ?",
                              (pid, p["agent"])).fetchone()
            if not agent or p["kind"] in ("task_mix", "model") and agent["def_status"] == "retired":  # no runs for it
                raise GateError(409, "AGENT_GONE", f"Agent {p['agent']} is no longer in the crew. Reject the proposal.")
            added = _checked_text(p["kind"], p["text"] if text is None else text)
            if p["kind"] == "model":
                if json.loads(p["evidence"]).get("models", {}).get(p["agent"]) != _model(c, pid, p["agent"]):
                    raise GateError(409, "MODEL_CHANGED", "The model changed since the review, so nothing was changed. "
                                    "Reject the proposal, or start a new review.")
                model_edit.set_model(c, prompt_edit._project(c, pid), p["agent"], added, data_dir, actor_id=actor,
                                     review=aid)
                applied = db.now()
            elif p["kind"] in TEXT_KINDS:
                approval = _role_gate(c, bus, pid, p, agent, added, events)
            else:
                _task_mix(c, pid, p["agent"], added)
                applied = db.now()
        state = "accepted" if accept else "rejected"
        c.execute("UPDATE appraisal_proposal SET state = ?, approval_id = ?, decided_by = ?, applied_at = ? WHERE"
                  " project_id = ? AND appraisal_id = ? AND section = ? AND item = ?",
                  (state, approval, actor, applied, pid, aid, section, item))
        audit.record(c, pid, f"{state} review proposal", "appraisal", aid,
                     {"section": section, "item": item, "kind": p["kind"], "agent": p["agent"], "approval": approval,
                      "changed": accept and text is not None}, actor_id=actor)
        c.commit()
    except BaseException:
        c.rollback()
        raise
    for event, raised in events:
        approvals.publish(bus, event, raised)
