"""Batches of open questions from one agent (moshpit_ask_batch).

Each item becomes one open "stuck" gate with a number that is unique in the project (Q-1, Q-2, ...).
The whole batch is stored in one transaction: all items or none, and no number is used by a failed batch.
Every refusal text is fixed per check. It names the item and the field and never repeats the input.
"""

import sqlite3

from moshpit import db
from moshpit.gates import approvals
from moshpit.gates.routing import KINDS_TEXT, known_kind

MAX_ITEMS = 10
MAX_QUESTION, MAX_WHY, MAX_SUGGESTED, MAX_OPTION, MAX_OPTIONS = 500, 300, 300, 100, 10
FIELDS = ("question", "why", "suggested_answer", "options", "kind")
TEXT_LIMITS = (("question", MAX_QUESTION), ("why", MAX_WHY), ("suggested_answer", MAX_SUGGESTED))
KIND_ASK = f"set kind to {KINDS_TEXT}"
MAX_KIND_ASKS = 10  # per run: rewording a question cannot keep it going round for ever


class QuestionError(ValueError):
    """The batch is refused. The message is safe to show to the agent."""


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _text(n: int, raw: dict, name: str, limit: int) -> str:
    if name not in raw:
        raise QuestionError(f"question {n}: {name} is missing")
    v = raw[name]
    if not isinstance(v, str):
        raise QuestionError(f"question {n}: {name} is not a string")
    v = v.strip()
    if not v:
        raise QuestionError(f"question {n}: {name} is empty")
    if len(v) > limit:
        raise QuestionError(f"question {n}: {name} is over {limit} characters")
    return v


def _options(n: int, raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise QuestionError(f"question {n}: options is not a list")
    if len(raw) > MAX_OPTIONS:
        raise QuestionError(f"question {n}: options has more than {MAX_OPTIONS} entries")
    out = []
    for i, o in enumerate(raw, 1):
        if not isinstance(o, str):
            raise QuestionError(f"question {n}: options entry {i} is not a string")
        o = o.strip()
        if not o:
            raise QuestionError(f"question {n}: options entry {i} is empty")
        if len(o) > MAX_OPTION:
            raise QuestionError(f"question {n}: options entry {i} is over {MAX_OPTION} characters")
        out.append(o)
    return out


def check_batch(raw: object) -> list[dict]:
    """The cleaned items, or QuestionError. Only the four known fields are accepted (an allow list)."""
    if not isinstance(raw, list):
        raise QuestionError("questions must be a list")
    if not raw:
        raise QuestionError("questions is empty")
    if len(raw) > MAX_ITEMS:
        raise QuestionError(f"questions has more than {MAX_ITEMS} items")
    items: list[dict] = []
    seen: dict[str, int] = {}
    for n, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            raise QuestionError(f"question {n}: not an object")
        if any(k not in FIELDS for k in r):
            raise QuestionError(f"question {n}: unknown field")
        texts = {name: _text(n, r, name, limit) for name, limit in TEXT_LIMITS}
        key = _norm(texts["question"])
        # kind is the asker's claim: a known value is kept, anything else is stored as None (not classified)
        item = {**texts, "options": _options(n, r.get("options")), "kind": known_kind(r.get("kind"))}
        if key in seen:
            raise QuestionError(f"question {n}: repeats question {seen[key]}")
        seen[key] = n
        items.append(item)
    return items


def question_key(question: str) -> str:
    """What makes two questions of a run the same one: case, spacing and the closing mark do not count."""
    return _norm(question).rstrip(" ?.!")


def needs_kind(kind: object, question: str, asked: set[str]) -> bool:
    """Whether to hand the question back to the agent for its kind. Once per question: sent again without one, it is
    taken and goes to the human, never to the lead. `asked` belongs to the run."""
    key = question_key(question)
    if known_kind(kind) or key in asked or len(asked) >= MAX_KIND_ASKS:
        return False
    asked.add(key)
    return True


def next_number(conn: sqlite3.Connection, project_id: str) -> int:
    """One more than the highest number any question of this project has had. Call it inside the write lock."""
    row = conn.execute("SELECT MAX(json_extract(payload, '$.number')) AS n FROM approval"
                       " WHERE project_id = ? AND gate = 'stuck'", (project_id,)).fetchone()
    return int(row["n"] or 0) + 1


def raise_batch(conn: sqlite3.Connection, bus, project_id: str, items: list[dict], *, role: str | None,
                agent_id: str | None, run_id: str | None, task_id: str | None) -> list[dict]:
    """Store the items as open questions, numbered in order. Returns the approvals.

    The write lock is taken first, so two batches in one project never get the same number. Any error, or a
    gate rule that would decide a question by itself, rolls everything back."""
    published: list[dict] = []
    db.begin_write(conn)
    try:
        n = next_number(conn, project_id)
        out = []
        for i, it in enumerate(items):
            payload = {"question": it["question"], "number": n + i, "why": it["why"],
                       "suggested_answer": it["suggested_answer"], "options": it["options"], "asked_by": role,
                       "kind": it["kind"]}
            res = approvals.raise_gate(conn, None, project_id, "stuck", f"Q-{n + i}: {it['question']}"[:200], role=role,
                                       task_id=task_id, agent_id=agent_id, run_id=run_id, payload=payload,
                                       defer=published)
            if res.outcome != "pending" or res.approval is None:
                raise QuestionError("a gate rule answers these questions by itself: go on with your suggested answers")
            out.append(res.approval)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    for event, a in published:
        approvals.publish(bus, event, a)
    return out
