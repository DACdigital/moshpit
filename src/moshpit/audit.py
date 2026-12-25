"""Append-only audit log. Call record() inside the same transaction as the change."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from moshpit.db import dumps, new_uid, now


_KINDS = {"human": "person", "lead": "lead", "mcp": "po_agent", "auto": "policy"}
# one holder per decision: a task started inside the block keeps the holder, which is emptied when the block ends
_decision: ContextVar[list[dict] | None] = ContextVar("decision", default=None)


def approver(decider_kind: str | None, decided_by: str | None) -> dict | None:
    """Who decided, as stored in `detail.approved_by`: {"kind": person, lead, po_agent or policy, "id": ...}. None when
    the decision does not say (old rows)."""
    kind = _KINDS.get(decider_kind or "")
    return {"kind": kind, "id": decided_by} if kind else None


@contextmanager
def approved(decider_kind: str | None, decided_by: str | None) -> Iterator[None]:
    """The rows written inside are steps moshpit takes because of this decision: moshpit is the actor and the decider
    is named in `detail.approved_by`. A step that is moshpit's own (actor moshpit) stays as it is, unless the policy
    decided. With an unknown decider nothing changes."""
    by = approver(decider_kind, decided_by)
    holder = [by] if by else []
    token = _decision.set(holder)
    try:
        yield
    finally:
        holder.clear()
        _decision.reset(token)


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
    own: bool = False,  # the decider's own act: it keeps its actor inside `approved`
) -> None:
    held = _decision.get()
    if held and not own and (actor_type != "moshpit" or held[0]["kind"] == "policy"):
        detail = {**(detail or {}), "approved_by": held[0]}
        actor_type = actor_id = "moshpit"
    ts = now()
    conn.execute(
        "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type,"
        " object_id, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (new_uid(), project_id, ts, actor_type, actor_id, action, object_type, object_id,
         dumps(detail or {}), ts),
    )


def list_events(conn: sqlite3.Connection, project_id: str, cursor: int | None = None, limit: int = 50):
    """Newest first. Returns (items, next_cursor); cursor is the last id of the previous page."""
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
