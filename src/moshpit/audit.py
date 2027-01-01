"""Append-only audit log. Call record() inside the same transaction as the change."""

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from moshpit.db import INT64_MAX, dumps, new_uid, now


_KINDS = {"human": "person", "lead": "lead", "mcp": "po_agent", "auto": "policy"}
# one holder per decision: a task started inside the block keeps the holder, which is emptied when the block ends
_decision: ContextVar[list[dict] | None] = ContextVar("decision", default=None)

_outside: ContextVar[list[str] | None] = ContextVar("outside", default=None)


def approver(decider_kind: str | None, decided_by: str | None) -> dict | None:
    """Who decided, as stored in `detail.approved_by`: {"kind": person, lead, po_agent or policy, "id": ...}. None when
    the decision does not say (old rows)."""
    kind = _KINDS.get(decider_kind or "")
    return {"kind": kind, "id": decided_by} if kind else None


def decider_of(approval: dict) -> tuple[str | None, str | None]:
    """(decider_kind, decided_by) as the records name them. A gate that a recorded decision covers was approved by a
    rule, not by the lead: the policy, with that decision's number."""
    kind, by = approval.get("decider_kind"), approval.get("decided_by")
    if (kind, by) != ("lead", "lead"):  # moshpit stores a covered gate so; a lead agent has its own id
        return kind, by
    payload = approval.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    return ("auto", payload["covered_by"]) if payload.get("covered_by") else (kind, by)


@contextmanager
def approved(decider_kind: str | None, decided_by: str | None) -> Iterator[None]:
    """The rows written inside are steps moshpit takes because of this decision: moshpit is the actor and the decider
    is named in `detail.approved_by`. A step that is moshpit's own (actor moshpit) stays as it is, unless the policy
    decided. With an unknown decider nothing changes, so `approved(None, None)`
    keeps a row the decider's own inside an outer block."""
    by = approver(decider_kind, decided_by)
    holder = [by] if by else []
    token = _decision.set(holder)
    try:
        yield
    finally:
        holder.clear()
        _decision.reset(token)


@contextmanager
def outside(caller: str) -> Iterator[None]:
    """The rows written inside come from a call of an outside agent: one that would be a person's is booked as
    mcp/<caller>. Who decided stays in `detail.approved_by`. Work started inside drops the mark when the block ends, unless it was started with `lasting_task`."""
    holder = [caller]
    token = _outside.set(holder)
    try:
        yield
    finally:
        holder.clear()
        _outside.reset(token)


def lasting_task(start: Callable[[], asyncio.Task]) -> asyncio.Task:
    """The task that `start` makes, for a step that may go on after the call that asked for it: it has the caller's
    mark until it ends."""
    caller = _outside.get()
    if not caller:
        return start()
    holder = [caller[0]]
    token = _outside.set(holder)
    try:
        task = start()  # a task copies the context of its maker
    finally:
        _outside.reset(token)
    task.add_done_callback(lambda _: holder.clear())
    return task


def words(decider_kind: str | None, decided_by: str | None, person: str) -> str:
    """The decider as a text says it. `person` is the word for a person there. "" when the decision does not say."""
    return {"human": person, "lead": "the lead agent", "mcp": f"po agent {decided_by or 'moshpit'}",
            "auto": "moshpit (automatic by gate policy)"}.get(decider_kind or "", "")


def record(
    conn: sqlite3.Connection,
    project_id: str | None,
    action: str,
    object_type: str,
    object_id: str,
    detail: dict | None = None,
    actor_type: str = "human",
    actor_id: str = "local",
) -> None:
    held, caller = _decision.get(), _outside.get()
    as_person = actor_type == "human"  # before a decision renames the row
    if held and (actor_type != "moshpit" or held[0]["kind"] == "policy"):
        detail = {**(detail or {}), "approved_by": held[0]}
        actor_type = actor_id = "moshpit"
    if caller and as_person:
        actor_type, actor_id = "mcp", caller[0]
    ts = now()
    conn.execute(
        "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type,"
        " object_id, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (new_uid(), project_id, ts, actor_type, actor_id, action, object_type, object_id,
         dumps(detail or {}), ts),
    )


CURSOR_MAX = INT64_MAX  # the largest audit cursor: past this edge sqlite raises OverflowError, not an empty page


def list_events(conn: sqlite3.Connection, project_id: str, cursor: int | None = None, limit: int = 50):
    """Newest first. Returns (items, next_cursor); cursor is the last id of the previous page. Whoever takes the
    cursor from outside bounds it to 0..CURSOR_MAX first."""
    sql = "SELECT * FROM audit_event WHERE project_id = ?"
    args: list = [project_id]
    if cursor is not None:
        sql += " AND id < ?"
        args.append(cursor)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit + 1)
    rows = conn.execute(sql, args).fetchall()
    items = [{**dict(r), "detail": json.loads(r["detail"])} for r in rows[:limit]]
    return items, (items[-1]["id"] if len(rows) > limit else None)
