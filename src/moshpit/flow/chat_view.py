"""What the Chat page and the PO inbox show of a card of the chat: the lines on it and where it stands."""

import json
import sqlite3

from moshpit.flow import chat_apply, replan
from moshpit.gates import approvals

_CARD_ROWS = ("SELECT id FROM approval WHERE project_id = ? AND gate = 'proposal'"
              " AND json_extract(payload, '$.card') IS NOT NULL")


def _detail(conn: sqlite3.Connection, pid: str, aid: str, *actions: str) -> tuple[str, dict] | None:
    """(action, detail) of the newest of these audit rows of the card."""
    row = conn.execute(f"SELECT action, detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action IN"
                       f" ({','.join('?' * len(actions))}) ORDER BY id DESC LIMIT 1", (pid, aid, *actions)).fetchone()
    return (row["action"], json.loads(row["detail"])) if row else None


def _state(conn: sqlite3.Connection, pid: str, a: dict) -> tuple[str, str | None, list[str]]:
    """(state, why it was refused or failed, the tasks it added). `accepted` waits for its turn, `planning` has its
    planner."""
    if a["status"] != "approved":
        return a["status"], a["decision_note"] if a["status"] == "rejected" else None, []
    if end := _detail(conn, pid, a["id"], chat_apply.APPLIED, chat_apply.NOT_APPLIED):
        action, detail = end
        if action == chat_apply.APPLIED:
            return "applied", None, detail.get("tasks", [])
        return "not_applied", detail.get("reason"), []
    started = _detail(conn, pid, a["id"], replan.ACTION, replan.NOT_STARTED)
    return "planning" if started and started[0] == replan.ACTION else "accepted", None, []


def _specs_wait(conn: sqlite3.Connection, pid: str, tasks: list[str], changed: list[str]) -> bool:
    """A spec of an item the card changed, or of one that got one of these tasks, waits for a decision."""
    marks, items = ",".join("?" * len(tasks)), ",".join("?" * len(changed))
    return bool(conn.execute(
        f"SELECT 1 FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'open' AND"
        f" (json_extract(payload, '$.item_id') IN (SELECT item_id FROM task WHERE project_id = ? AND id IN ({marks}))"
        f" OR json_extract(payload, '$.item_id') IN ({items}))", (pid, pid, *tasks, *changed)).fetchone())


def view(conn: sqlite3.Connection, pid: str, a: dict) -> dict:
    """The card of approval `a` as a page draws it. The brief is only the lines that go and come."""
    pl = a["payload"]
    card = pl["card"]
    state, reason, tasks = _state(conn, pid, a)
    changed = [c["item"] for c in card["changes"] if c["kind"] == "changed"]
    specs_wait = state == "applied" and _specs_wait(conn, pid, tasks, changed)
    return {"id": a["id"], "at": a["created_at"], "decided_at": a["decided_at"], "state": state, "reason": reason,
            "tasks": tasks, "specs_wait": specs_wait, "title": pl["title"], "why": pl["why"],
            "cost": pl["effect_cost"], "risk": pl["effect_risk"], "milestones": card["milestones"],
            "running": card["running"], "untouched": card["untouched"],
            "brief": [{"title": b["title"], "lines": b["lines"]} for b in card["brief"]]}


def put_on(conn: sqlite3.Connection, pid: str, messages: list[dict]) -> list[dict]:
    """Give each message its `cards`: a card hangs under the answer to the message it was made for, and under that
    message while there is no answer."""
    for m in messages:
        m["cards"] = []
    by_id = {m["id"]: m for m in messages}
    answers = {m["reply_to"]: m for m in messages if m["reply_to"]}
    for row in conn.execute(f"{_CARD_ROWS} ORDER BY rowid", (pid,)):
        a = approvals.get(conn, pid, row["id"])
        if under := answers.get(a["payload"]["chat"]) or by_id.get(a["payload"]["chat"]):
            under["cards"].append(view(conn, pid, a))
    return messages
