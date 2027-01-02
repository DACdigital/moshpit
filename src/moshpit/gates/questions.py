"""Batches of open questions from one agent (moshpit_ask_batch).

Each item becomes one open "stuck" gate with a number that is unique in the project (Q-1, Q-2, ...).
The whole batch is stored in one transaction: all items or none, and no number is used by a failed batch.
Every refusal text is fixed per check. It names the item and the field and never repeats the input.
"""

import sqlite3
import unicodedata

from moshpit import db
from moshpit.gates import approvals
from moshpit.gates.routing import KINDS_TEXT, known_kind

MAX_ITEMS = 10
MAX_QUESTION, MAX_WHY, MAX_SUGGESTED, MAX_OPTION, MAX_OPTIONS = 500, 300, 300, 100, 10
# the plain fields a person reads (payload.plain): shorter than the agent's own question, and 2 to 4 options
PLAIN_QUESTION, PLAIN_WHY, OPTION_EFFECT = 300, 300, 300
MIN_PLAIN_OPTIONS, MAX_PLAIN_OPTIONS = 2, 4
FIELDS = ("question", "why", "suggested_answer", "options", "option_effects", "kind")
TEXT_LIMITS = (("question", MAX_QUESTION), ("why", MAX_WHY), ("suggested_answer", MAX_SUGGESTED))
KIND_ASK = f"set kind to {KINDS_TEXT}"
EFFECTS_ASK = "add option_effects, one sentence per option, in the same order"
MAX_KIND_ASKS = 10  # per run: rewording a question cannot keep it going round for ever


class QuestionError(ValueError):
    """The batch is refused. The message is safe to show to the agent."""


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _looks(option: str) -> str:
    """What a person can tell apart on a button: no invisible characters, and not the mark the page adds itself."""
    seen = "".join(c for c in option if unicodedata.category(c) != "Cf")
    return _norm(_norm(seen).replace("(recommended)", ""))


def _text(raw: object, name: str, limit: int, at: str = "") -> str:
    if raw is None:
        raise QuestionError(f"{at}{name} is missing")
    if not isinstance(raw, str):
        raise QuestionError(f"{at}{name} is not a string")
    v = raw.strip()
    if not v:
        raise QuestionError(f"{at}{name} is empty")
    if len(v) > limit:
        raise QuestionError(f"{at}{name} is over {limit} characters")
    return v


def _entries(name: str, raw: list[object], limit: int, at: str = "") -> list[str]:
    """The cleaned entries of a list field. Every refusal names the entry and never repeats it.

    The caller has checked that `raw` is a list: each public refusal for a field that is not a list is made before
    this runs, with the field's own text."""
    out: list[str] = []
    for i, o in enumerate(raw, 1):
        if not isinstance(o, str):
            raise QuestionError(f"{at}{name} entry {i} is not a string")
        o = o.strip()
        if not o:
            raise QuestionError(f"{at}{name} entry {i} is empty")
        if len(o) > limit:
            raise QuestionError(f"{at}{name} entry {i} is over {limit} characters")
        out.append(o)
    return out


def _effects(effects: object, options: list[str], at: str = "") -> list[str]:
    """One effect per option, in the same order. The count is checked first: it is the whole of a mismatch."""
    if not isinstance(effects, list):
        raise QuestionError(f"{at}option_effects is not a list")
    if len(effects) != len(options):
        raise QuestionError(f"{at}option_effects does not match options")
    return _entries("option_effects", effects, OPTION_EFFECT, at)


def _options(n: int, raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise QuestionError(f"question {n}: options is not a list")
    if len(raw) > MAX_OPTIONS:
        raise QuestionError(f"question {n}: options has more than {MAX_OPTIONS} entries")
    return _entries("options", raw, MAX_OPTION, f"question {n}: ")


def check_plain(fields: object, recommendation: object) -> dict:
    """The plain fields of a question a person decides, cleaned: question, why, 2 to 4 options, one effect per option
    and the recommendation, which must be one of those options.

    QuestionError names the first field that is wrong with a fixed text. It never repeats what it was given: the
    agent's words belong on the card, not in the refusal."""
    if not isinstance(fields, dict):
        raise QuestionError("the plain fields are not an object")
    question = _text(fields.get("question"), "question", PLAIN_QUESTION)
    why = _text(fields.get("why"), "why", PLAIN_WHY)
    raw = fields.get("options")
    if raw is None:
        raise QuestionError("options is missing")
    if not isinstance(raw, list):
        raise QuestionError("options is not a list")
    if len(raw) < MIN_PLAIN_OPTIONS:
        raise QuestionError(f"options has fewer than {MIN_PLAIN_OPTIONS} entries")
    if len(raw) > MAX_PLAIN_OPTIONS:
        raise QuestionError(f"options has more than {MAX_PLAIN_OPTIONS} entries")
    options = _entries("options", raw, MAX_OPTION)
    if len({_looks(o) for o in options}) != len(options):  # two buttons that read the same could decide differently
        raise QuestionError("options has the same entry twice")
    effects = fields.get("option_effects")
    if effects is None:
        raise QuestionError("option_effects is missing")
    checked = _effects(effects, options)
    if recommendation is None:
        raise QuestionError("recommendation is missing")
    # not a string: it cannot be one of the options, so the test below refuses it with the same fixed text
    rec = recommendation.strip() if isinstance(recommendation, str) else ""
    if rec not in options:
        raise QuestionError("recommendation is not one of the options")
    return {"question": question, "why": why, "options": options, "option_effects": checked, "recommendation": rec}


def check_as_proposed(raw: object, options: list[str]) -> str:
    """The option of a spec approval that approves the text as it stands. The lead says which: it is never read from
    the recommendation or from the words of an option, as either can stand for a change."""
    if raw is None:
        raise QuestionError("as_proposed is missing")
    picked = raw.strip() if isinstance(raw, str) else ""
    if picked not in options:
        raise QuestionError("as_proposed is not one of the options")
    return picked


def needs_effects(to_person: bool, options: list[str], option_effects: object) -> bool:
    """Whether a question must carry option_effects: it goes straight to a person, it lists options and it has none.

    An effect describes an option, so a question with no options has nothing to describe and needs none. The rule is
    here once, so a direct ask (check_ask) and one item of a batch (runs.manager.ask_batch) refuse for the same
    reason."""
    return to_person and bool(options) and option_effects is None


def check_ask(why: object, option_effects: object, options: object, *, to_person: bool) -> str:
    """The fixed refusal for the `why` and `option_effects` of a direct ask, or "" when the question may go.

    A question that goes straight to a person (routing.goes_to_person) must carry both: that person reads the question
    without the code or the plan, so it says why it matters and what each option does. When an agent seat decides it,
    the two fields are optional, but what is given is still checked. Only the first wrong field is named."""
    listed = options if isinstance(options, list) else []
    try:
        if why is None:
            if to_person:
                raise QuestionError("why is missing")
        else:
            _text(why, "why", PLAIN_WHY)
        if option_effects is not None:
            _effects(option_effects, listed)
        elif needs_effects(to_person, listed, option_effects):
            raise QuestionError("option_effects is missing")
    except QuestionError as e:
        return str(e)
    return ""


def check_batch(raw: object) -> list[dict]:
    """The cleaned items, or QuestionError. Only the known fields are accepted (an allow list)."""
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
        at = f"question {n}: "
        texts = {name: _text(r.get(name), name, limit, at) for name, limit in TEXT_LIMITS}
        key = _norm(texts["question"])
        # kind is the asker's claim: a known value is kept, anything else is stored as None (not classified)
        options = _options(n, r.get("options"))
        item = {**texts, "options": options, "kind": known_kind(r.get("kind"))}
        # what each option does: one effect per option, and needed when a person reads the item and it lists options
        if r.get("option_effects") is not None:
            item["option_effects"] = _effects(r["option_effects"], options, at)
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
            if it.get("option_effects"):  # what each option does, one per option, when the agent gave them
                payload["option_effects"] = it["option_effects"]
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
