"""A person's move of a task in the one order. A task cannot come to stand above one it waits for: the page offers to
move both. A move names the order version it read, so two people cannot move past each other unseen.
Not an MCP tool: agents get no way to move a task, they can only propose it. The HTTP route has no check of its own,
like the other roadmap routes."""

import sqlite3

from moshpit import audit, db
from moshpit.flow import order, plan
from moshpit.gates.errors import GateError


def waits(c: sqlite3.Connection, pid: str, ids: list[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(direct, reach): task id -> the open tasks it waits for itself, and also through others. A task that is in its
    own reach is in a loop of waits."""
    rows = {r["id"]: dict(r) for r in c.execute("SELECT id, item_id, owns FROM task WHERE project_id = ?", (pid,))}
    by_item: dict[str, list[str]] = {}
    for tid in ids:
        by_item.setdefault(rows[tid]["item_id"], []).append(tid)
    direct = {tid: {x for hold in plan.task_hold(c, pid, rows[tid]) for x in by_item.get(hold, [hold])} & set(ids)
              for tid in ids}
    reach: dict[str, set[str]] = {}
    for tid in ids:
        seen: set[str] = set()
        todo = list(direct[tid])
        while todo:
            other = todo.pop()
            if other not in seen:
                seen.add(other)
                todo.extend(direct[other])
        reach[tid] = seen
    return direct, reach


def _needs(c: sqlite3.Connection, pid: str, ids: list[str]) -> dict[str, set[str]]:
    """What a move has to respect: a wait inside a loop does not count."""
    reach = waits(c, pid, ids)[1]
    return {tid: {u for u in reach[tid] if tid not in reach[u]} for tid in ids}


def _check(c: sqlite3.Connection, pid: str, task: str, before: str | None, version: int, open_: list[str]) -> None:
    now = c.execute("SELECT order_version FROM project WHERE id = ?", (pid,)).fetchone()[0]
    if version != now:
        last = c.execute("SELECT actor_id, object_id FROM audit_event WHERE project_id = ? AND action = 'moved task'"
                         " ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
        who = f"{last['actor_id']} moved {last['object_id']}" if last else "the order changed"
        if last and last["object_id"] in open_:
            who += f" to place {open_.index(last['object_id']) + 1}"
        raise GateError(409, "ORDER_CHANGED", f"{who} since this order was read: load it again, then move")
    for tid in filter(None, (task, before)):
        if not c.execute("SELECT 1 FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone():
            raise GateError(404, "NOT_FOUND", f"no task {tid}")
        if tid not in open_:
            raise GateError(409, "NOT_OPEN", f"{tid} is done or cancelled: only open tasks have a place")
    if task == before:
        raise GateError(422, "BAD_MOVE", f"{task} cannot stand before itself")


def move(c: sqlite3.Connection, pid: str, task: str, before: str | None, *, version: int, both: bool, reason: str,
         actor_id: str) -> dict:
    """Put `task` above `before` (None: at the end). With `both`, what would be left on the wrong side of it goes
    along. Returns {order, version, moved}."""
    db.begin_write(c)
    try:
        open_ = order.open_order(c, pid)
        _check(c, pid, task, before, version, open_)
        rest = [t for t in open_ if t != task]
        new = rest.copy()
        new.insert(new.index(before) if before else len(new), task)
        if new == open_:
            raise GateError(409, "NO_CHANGE", f"{task} is already there; nothing was recorded")
        needs = _needs(c, pid, open_)
        at = new.index(task)
        # what it waits for and would stand below it, then what waits for it and would stand above it
        first = [t for t in new[at + 1:] if t in needs[task]]
        then = [t for t in new[:at] if task in needs[t]]
        block = [*first, task, *then]
        if first or then:
            if not both:
                said = [f"{task} waits for {', '.join(first)}"] if first else []
                if then:
                    said.append(f"{', '.join(then)} {'wait' if len(then) > 1 else 'waits'} for {task}")
                raise GateError(409, "WAITS_FOR", f"{'; '.join(said)}: move them together",
                                files=[f"needs:{t}" for t in first] + [f"needed_by:{t}" for t in then])
            new = [t for t in open_ if t not in block]  # the block takes the place asked for, counted without it
            where = sum(t not in block for t in open_[:open_.index(before)]) if before else len(new)
            new[where:where] = block
            if new == open_:
                raise GateError(409, "NO_CHANGE", "they already stand like that; nothing was recorded")
        placed = {r[0] for r in c.execute("SELECT id FROM task WHERE project_id = ? AND place IS NOT NULL", (pid,))}
        last = max(n for n, t in enumerate(new) if t in placed or t in block)
        order.number(c, pid, new[:last + 1])
        c.execute("UPDATE project SET order_version = ? WHERE id = ?", (version + 1, pid))
        audit.record(c, pid, "moved task", "task", task, {"before": before, "moved": block, "reason": reason.strip()},
                     actor_type="human", actor_id=actor_id)
        c.commit()
    except BaseException:
        c.rollback()
        raise
    return {"order": order.open_order(c, pid), "version": version + 1, "moved": block}
