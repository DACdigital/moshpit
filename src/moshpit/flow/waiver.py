"""A person's waiver for one merge: scenarios of earlier items that a task's merge check named may stay as they are,
for the commit that was checked. Stored as audit rows only moshpit writes; a new commit leaves them behind."""

import json
import sqlite3

from moshpit import audit
from moshpit.gates import tasks
from moshpit.gates.errors import GateError
from moshpit.gitsafe import branch_sha

ACTION = "waived scenarios for merge"
NAMED = ("broke", "red", "not_run")  # the lists of a refused check that name earlier scenarios, see earlier.run


def covered_by(reason: str) -> tuple[str, ...]:
    """What a waiver given for `reason` lets through. A person who accepted "could not run" or "red on main" has not
    accepted that the branch breaks the scenario."""
    return NAMED if reason == "broke" else ("red", "not_run")


def _rows(conn: sqlite3.Connection, pid: str, tid: str, action: str) -> list[dict]:
    return [json.loads(r["detail"] or "{}") for r in conn.execute(
        "SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ? AND action = ?"
        " ORDER BY id", (pid, tid, action))]


def grant(conn: sqlite3.Connection, project: dict, tid: str, item: str, scenarios: list[str], note: str, reason: str,
          actor_id: str) -> dict:
    """Record the waiver. Only scenarios the task's last refused merge check named, while its branch is still at the
    commit that check ran on, and for the `reason` the person was shown: a newer check may say something worse."""
    note = note.strip()
    if not note:
        raise GateError(422, "NOTE_REQUIRED", "say why these scenarios may stay as they are")
    t = tasks.get(conn, project["id"], tid)
    now = {s: e["reason"] for e in offered(conn, project, tid) if e["item"] == item for s in e["scenarios"]}
    head = branch_sha(project["repo_path"], t["branch"]) if t.get("branch") else None
    again = {s for i, s, _ in waived(conn, project["id"], tid, head) if i == item}  # a second click: not an error
    if not scenarios or not set(scenarios) <= set(now) | again:
        raise GateError(422, "NOTHING_TO_WAIVE", f"the last merge check of {tid} did not refuse these scenarios of "
                        f"{item} for its current commit; ask for the merge again and look at what it names")
    if any(now.get(s, reason) != reason for s in scenarios):
        raise GateError(409, "REASON_CHANGED", "the merge check says something else about these scenarios than you were "
                        "shown: reload the page and read it again")
    detail = {"item": item, "scenarios": sorted(set(scenarios)), "note": note, "head": head,
              "reasons": {s: now[s] for s in sorted(set(scenarios)) if s in now}}
    audit.record(conn, project["id"], ACTION, "task", tid, detail, actor_type="human", actor_id=actor_id)
    return detail


def offered(conn: sqlite3.Connection, project: dict, tid: str) -> list[dict]:
    """[{item, reason, scenarios}]: what the task's last refused merge check named for the branch as it is, and no
    waiver covers. `reason` is the list of the check: broke, red or not_run."""
    t = tasks.get(conn, project["id"], tid)
    last = (_rows(conn, project["id"], tid, "merge check failed") or [{}])[-1]
    try:
        head = branch_sha(project["repo_path"], t["branch"])
    except GateError:  # no branch to read
        return []
    if last.get("head") != head:  # no refused check, or of another commit
        return []
    gone = waived(conn, project["id"], tid, head)
    named: dict[tuple[str, str], set[str]] = {}
    for key in NAMED:
        for e in last.get(key, ()):
            named.setdefault((e["item"], key), set()).update(
                s["id"] for s in e["scenarios"] if (e["item"], s["id"], key) not in gone)
    return [{"item": item, "reason": key, "scenarios": sorted(ids)} for (item, key), ids in sorted(named.items()) if ids]


def waived(conn: sqlite3.Connection, pid: str, tid: str, head: str | None) -> dict[tuple[str, str, str], str]:
    """{(item, scenario id, what is let through): the person's note} for the task's branch at `head`."""
    return {(d["item"], s, key): d["note"] for d in _rows(conn, pid, tid, ACTION) if d["head"] == head
            for s, reason in d["reasons"].items() for key in covered_by(reason)}


def apply(lists: dict[str, list[dict]], waivers: dict[tuple[str, str, str], str]) -> list[dict]:
    """Take the waived scenarios out of the check's lists (in place). Returns what was taken out, as the merge card
    shows it. An entry that names no scenario (the command failed all the same) stays: nobody can have waived it."""
    taken: dict[tuple[str, str, str], set[str]] = {}
    for key, entries in lists.items():
        kept = []
        for e in entries:
            left = [s for s in e["scenarios"] if (e["item"], s["id"], key) not in waivers]
            for s in e["scenarios"]:
                if (note := waivers.get((e["item"], s["id"], key))) is not None:
                    taken.setdefault((e["item"], note, key), set()).add(s["id"])
            if left or not e["scenarios"]:
                kept.append(e | {"scenarios": left})
        lists[key] = kept
    return [{"item": item, "scenarios": sorted(ids), "note": note, "reason": key}
            for (item, note, key), ids in taken.items()]
