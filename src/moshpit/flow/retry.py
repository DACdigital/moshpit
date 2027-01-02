"""Retry review: which stuck tasks may be sent through the review step again, and how often the lead may do it.

The cause of a stuck task is the `via` of the transition that made it stuck (the audit row moshpit wrote). Only a
task that the review step stuck is retried; a builder that gave up, a hand-made stuck and every other cause are not.
That list is one allow-list here, read by the service function and by the home card."""

import json
import sqlite3
from collections.abc import Iterator

from moshpit import stops
from moshpit.flow import replan

TESTS_BACK = "sent the acceptance tests back"  # audit action
REFUSED_BACK = "sent back after a refused merge"  # audit action, written with the move to building
ASKED_AGAIN = "merge asked again"  # audit action on a rejected merge gate: the approval still counts, for its commit only
VIA = "review step"  # what review_step_failed writes on the transition
PERSON_VIA = "acceptance tests"  # the test task went back too often: only a person retries it
RED_VIA = "tests on merged code"  # the acceptance tests fail on the merged code: they wait for a new code task
WAITS = "waits for the test command"  # the audit action of `stuck_for_no_command`
NO_COMMAND = ("NO_TEST_COMMAND", "COMMAND_NOT_ACCEPTED")
RESTARTED = "task restarted"  # audit action
START_REFUSED = "task start refused"  # audit action: the setup command of a new task folder failed
# what set a task stuck when the lead may start it again: an escalation, a failed or silent start, a merge conflict,
# a builder that could not be restarted
LEAD_VIAS = ("gate", "moshpit", "merge", "builder restart")
LEAD_CAP = 2  # lead retries per task since a person last acted on it
CHECKS_CAP = 3  # merge checks of a code task that fail with the same acceptance tests, at which it stops
TESTS_CAP = 3  # times the test task goes back; the next one is a person's call
ROUNDS_CAP = 6  # "changes" verdicts in a row at which the task stops
MERGE_REJECTIONS_CAP = 3  # rejections of the merge by the lead in a row at which the task stops


def stuck_cause(c: sqlite3.Connection, pid: str, tid: str, via: str) -> str | None:
    """The note of the task's newest transition when that one made it stuck with this `via`, else None."""
    r = c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                  " AND action = 'changed task status' ORDER BY id DESC LIMIT 1", (pid, tid)).fetchone()
    d = json.loads(r["detail"] or "{}") if r else {}
    return d.get("note") if d.get("to") == "stuck" and d.get("via") == via else None


def stuck_via(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """The `via` of the newest transition of the task into stuck, or None."""
    for r in c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                       " AND action = 'changed task status' ORDER BY rowid DESC", (pid, tid)):
        d = json.loads(r["detail"] or "{}")
        if d.get("to") == "stuck":
            return d.get("via")
    return None


def review_step_stuck(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task is stuck and the review step is why."""
    row = c.execute("SELECT status, status_before_stuck FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
    if not row or row["status"] != "stuck":
        return False
    via = stuck_via(c, pid, tid)  # or a person's stop took it out of review
    return via in (VIA, PERSON_VIA, RED_VIA) or (via == stops.VIA and row["status_before_stuck"] == "review")


def setup_failed(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """What a check of the task said when its newest failed step was a failed setup, else None."""
    r = c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ? AND"
                  " action IN ('review step failed', 'merge request failed') ORDER BY id DESC LIMIT 1",
                  (pid, tid)).fetchone()
    d = json.loads(r["detail"]) if r else {}
    return d.get("message") if d.get("code") == "SETUP_FAILED" else None


def start_refused(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """Why the newest start of the task was refused by its setup command, while the person has not accepted or removed a
    setup command since."""
    r = c.execute("SELECT id, detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                  " AND action = ? ORDER BY id DESC LIMIT 1", (pid, tid, START_REFUSED)).fetchone()
    if not r or c.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_id = 'setup' AND id > ? AND action"
                          " IN ('command.adopted', 'command.set', 'command.removed')", (pid, r["id"])).fetchone():
        return None
    return json.loads(r["detail"])["message"]


def tests_red(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The test task is stuck because its tests fail on the merged code."""
    row = c.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
    return bool(row) and row["status"] == "stuck" and stuck_via(c, pid, tid) == RED_VIA


def restartable(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task is stuck and nothing else takes it on: no approval is open for it, it has no review to retry and no
    person's stop set it aside (that run is resumed)."""
    row = c.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
    if not row or row["status"] != "stuck" or review_step_stuck(c, pid, tid) or stuck_via(c, pid, tid) == stops.VIA:
        return False
    return not c.execute("SELECT 1 FROM approval WHERE project_id = ? AND task_id = ? AND status = 'open'",
                         (pid, tid)).fetchone()


def lead_may_restart(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """A `restartable` task the lead may start again in an autonomous project: one that the crew or moshpit set stuck
    (LEAD_VIAS, so none that a person set aside), whose work no person stopped, at most LEAD_CAP times since a person
    acted on it."""
    return (restartable(c, pid, tid) and stuck_via(c, pid, tid) in LEAD_VIAS and not stops.work_stopped_at(c, pid, tid)
            and sum(r["action"] == RESTARTED and r["actor_type"] == "agent" for r in _since_a_person(c, pid, tid)) < LEAD_CAP)


def stuck_for_no_command(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task is stuck because no test command was accepted when its review step ran. That is written down at that
    moment (`WAITS`), and any later move of the task comes after it."""
    if not review_step_stuck(c, pid, tid):
        return False
    row = c.execute("SELECT action FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                    " AND action IN ('changed task status', ?) ORDER BY id DESC LIMIT 1", (pid, tid, WAITS)).fetchone()
    return bool(row) and row["action"] == WAITS


def _by_a_person(row: sqlite3.Row) -> bool:
    """The audit row is a person's doing: their own act, or a step moshpit took because of their decision."""
    return row["actor_type"] == "human" or (json.loads(row["detail"] or "{}").get("approved_by") or {}).get("kind") == "person"


def lead_retries(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """Retries by the lead on this task since a person last did anything to it (see `_by_a_person`)."""
    return sum(r["action"] == "review retried" and r["actor_type"] == "agent"  # moshpit's own is not the lead's
               for r in _since_a_person(c, pid, tid))


def _since_a_person(c: sqlite3.Connection, pid: str, tid: str) -> Iterator[sqlite3.Row]:
    """The audit rows of the task, newest first, back to the last thing a person did to it."""
    for r in c.execute("SELECT action, actor_type, detail FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                       " AND object_id = ? ORDER BY id DESC", (pid, tid)):
        if _by_a_person(r):
            return
        yield r


def failed_with_tests(c: sqlite3.Connection, pid: str, tid: str, commit: str) -> int:
    """Merge checks of a code task that failed with this commit of the acceptance tests, since a person acted on the
    task or its review was retried."""
    n = 0
    for r in _since_a_person(c, pid, tid):
        if r["action"] == "review retried":
            break
        n += r["action"] == "merge check failed" and json.loads(r["detail"]).get("failed_with") == commit
    return n


def broke_earlier(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """The scenario of an earlier item ("R-1 S2") that CHECKS_CAP merge checks of this task broke, since a person acted
    on the task or its review was retried, else None."""
    seen: dict[str, int] = {}
    for r in _since_a_person(c, pid, tid):
        if r["action"] == "review retried":
            break
        if r["action"] == "merge check failed":
            for e in json.loads(r["detail"]).get("broke") or []:
                for name in [f"{e['item']} {s['id']}" for s in e["scenarios"]] or [e["item"]]:
                    seen[name] = seen.get(name, 0) + 1
    return next((name for name, n in seen.items() if n >= CHECKS_CAP), None)


def conflicts(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """Merge checks of the task that found a conflict with main, since a person acted on the task or its review was
    retried. They count with its failed test runs."""
    n = 0
    for r in _since_a_person(c, pid, tid):
        if r["action"] == "review retried":
            break
        n += r["action"] == "merge check failed" and json.loads(r["detail"]).get("reason") == "conflict"
    return n


def moved_main(c: sqlite3.Connection, pid: str, tid: str, head: str | None, main: str) -> str:
    """In plain words, why the newest merge check of this commit failed after main moved."""
    r = c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                  " AND action = 'merge check failed' ORDER BY id DESC LIMIT 1", (pid, tid)).fetchone()
    d = json.loads(r["detail"]) if r else {}
    if d.get("head") == head and d.get("reason") == "conflict":
        return f"{main} has moved, conflict in {', '.join(d.get('files') or []) or 'some files'}"
    return f"{main} has moved, and the merge check on it failed"


def tests_sent_back(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """Times moshpit or the lead sent the test task back since a person acted on it."""
    return sum(r["action"] == TESTS_BACK for r in _since_a_person(c, pid, tid))


def _item_and_first_replans(c: sqlite3.Connection, pid: str, tid: str) -> tuple[str | None, set[int]]:
    """The item of the task, and the audit rows that are the first replan of their proposal."""
    item = c.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()["item_id"]
    return item, {r[0] for r in c.execute("SELECT MIN(id) FROM audit_event WHERE project_id = ? AND action = ?"
                                          " GROUP BY object_id", (pid, replan.ACTION))}


def merge_rejections_in_a_row(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The lead's rejections of this task's merge since the count was last set to zero: by a person's rejection or other
    act, by a retry, or by the first replan of a proposal for its item."""
    item, first = _item_and_first_replans(c, pid, tid)
    n = 0
    for r in c.execute(
            "SELECT e.id, e.action, e.actor_type, e.detail, a.decider_kind FROM audit_event e LEFT JOIN approval a ON"
            " e.action = 'rejected approval' AND a.project_id = e.project_id AND a.id = e.object_id WHERE e.project_id = ?"
            " AND ((e.object_type = 'task' AND e.object_id = ?) OR e.action = ? OR (a.task_id = ? AND a.gate = 'merge'))"
            " ORDER BY e.id DESC", (pid, tid, replan.ACTION, tid)):
        d = json.loads(r["detail"] or "{}")
        if r["decider_kind"] == "lead":
            n += 1
        elif r["action"] == "review retried" or _by_a_person(r) \
                or (r["id"] in first and item in d.get("items", [])):
            break
    return n


def sent_back_for(c: sqlite3.Connection, pid: str, tid: str, code: str, commit: str) -> bool:
    """The task already went back to its builder because a merge request refused this commit with this code. Nobody's
    later act sets this aside: only a new commit can change what is refused."""
    return bool(c.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ? AND"
                          " action = ? AND json_extract(detail, '$.code') = ? AND json_extract(detail, '$.commit') = ?",
                          (pid, tid, REFUSED_BACK, code, commit)).fetchone())


def merge_was_rejected(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The newest merge gate of the task was rejected."""
    r = c.execute("SELECT status FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'merge'"
                  " ORDER BY rowid DESC LIMIT 1", (pid, tid)).fetchone()
    return bool(r) and r["status"] == "rejected"


def rejected_unchanged(c: sqlite3.Connection, pid: str, tid: str, head: str) -> sqlite3.Row | None:
    """The newest merge gate of the task, when it was rejected, `head` is still its commit, that commit was approved,
    and since the rejection nobody retried the review or acted on the task."""
    gate = c.execute("SELECT id, status, decider_kind, decision_note, payload FROM approval WHERE project_id = ? AND task_id = ?"
                     " AND gate = 'merge' ORDER BY rowid DESC LIMIT 1", (pid, tid)).fetchone()
    if not gate or gate["status"] != "rejected" or json.loads(gate["payload"]).get("head") != head:
        return None
    said = c.execute("SELECT verdict FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
                     (pid, tid)).fetchone()
    if not said or said["verdict"] != "approve":
        return None
    acted = c.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ? AND"
                      " (actor_type = 'human' OR action = 'review retried') AND id > (SELECT MAX(id) FROM audit_event"
                      " WHERE project_id = ? AND object_id = ? AND action = 'rejected approval')",
                      (pid, tid, pid, gate["id"])).fetchone()
    return None if acted else gate


def changes_in_a_row(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The "changes" verdicts on this task since the count was last set to zero: by an approve, by the lead's retry,
    by anything a person did to the task, or by a replan of its item, when that is the first replan of its proposal
    (a person approved the proposal; starting its replan again does not count). What moshpit does on its own does not.
    The reports of one reviewer run are one review."""
    item, first = _item_and_first_replans(c, pid, tid)
    runs: set = set()
    for r in c.execute("SELECT id, action, actor_type, detail FROM audit_event WHERE project_id = ? AND"
                       " ((object_type = 'task' AND object_id = ?) OR action = ?) ORDER BY id DESC",
                       (pid, tid, replan.ACTION)):
        d = json.loads(r["detail"] or "{}")
        if r["action"] == "reported review":
            if d.get("verdict") != "changes":
                break
            runs.add(d.get("run") or r["id"])
        elif _by_a_person(r) or (r["action"] == "review retried" and r["actor_type"] == "agent"):
            break
        elif r["id"] in first and item in d.get("items", []):
            break
    return len(runs)
