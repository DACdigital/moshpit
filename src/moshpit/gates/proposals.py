"""What the lead may accept of an advisor proposal. It may turn down any; it accepts only inside the agreed scope and
cost, and everything else goes to the human.

The lead says `inside_scope` with its reason. That word alone is weak, so the server also passes on what it can see
itself. It cannot judge whether a plain "change" is inside the scope: that stays on the lead's word."""

import json
import re
import sqlite3

_MONEY = re.compile(r"\b(budget\w*|spend\w*|price\w*|paid|licen[sc]e fees?|usd|eur|pln)\b|[$€]", re.I)
_SCOPE = re.compile(r"\b(scope|brief|decisions?|D-\d+)\b", re.I)

SAID_OUTSIDE = "the lead says it is not inside the agreed scope and cost"
NAMES_MONEY = "it names the budget or money"
NAMES_SCOPE = "it names the scope, the brief or an earlier decision"
NOT_A_NOTE = "the note the lead names is not a note of a person that still stands"


def person_wrote(conn: sqlite3.Connection, project_id: str, ref: str) -> bool:
    """Whether `ref` (an approval AP-n, or a decision D-n) of this project holds text a person wrote that still stands.
    Read from the database, which agents cannot write, never from the decisions file."""
    rows = conn.execute("SELECT action, object_id, detail FROM audit_event WHERE project_id = ? AND action IN"
                        " ('recorded decision', 'overrode decision') ORDER BY id", (project_id,)).fetchall()
    replaced: set[str] = set()
    by_person: set[str] = set()
    source: dict[str, str | None] = {}
    for r in rows:
        detail = json.loads(r["detail"] or "{}")
        if r["action"] == "overrode decision":  # only a person overrides
            replaced.add(r["object_id"])
            by_person.add(detail.get("new"))
            source[detail.get("new")] = source.get(r["object_id"])
        else:
            source.setdefault(r["object_id"], detail.get("approval"))
    if ref.startswith("D-"):
        if ref in replaced:
            return False
        if ref in by_person:
            return True
        ref = str(source.get(ref) or "")
    elif any(source.get(d) == ref for d in replaced):
        return False
    row = conn.execute("SELECT 1 FROM approval WHERE project_id = ? AND id = ? AND decider_kind = 'human'"
                       " AND status IN ('approved', 'rejected', 'answered')"
                       " AND (COALESCE(decision_note, '') != '' OR answer IS NOT NULL)", (project_id, ref)).fetchone()
    return row is not None


def why_for_the_human(conn: sqlite3.Connection, project_id: str, payload: dict, *, inside_scope: bool,
                      person_note: str | None) -> str | None:
    """Why the lead's acceptance is not enough, or None when it is. A note a person wrote makes bringing the brief in
    line with it no change of scope; it never covers money."""
    if not inside_scope:
        return SAID_OUTSIDE
    text = " ".join(str(payload.get(k) or "") for k in ("title", "changes", "effect_cost"))
    if _MONEY.search(text):
        return NAMES_MONEY
    if person_note:
        return None if person_wrote(conn, project_id, person_note.strip()) else NOT_A_NOTE
    if payload.get("kind") != "change":
        return f"a proposal to {payload.get('kind')} changes the scope"
    return NAMES_SCOPE if _SCOPE.search(text) else None
