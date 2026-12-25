"""Whether a task has an approval that counts, and what came of it.

An approval is the last review round. It counts for the task, not for one commit: moshpit runs the checks on a later commit
and the merge goes on, and the merge gate shows what changed since the review. A new round begins only when the merge is
rejected, a review asks for changes, or somebody sends the task back. moshpit sending it back by itself, to bring main in or
to fix a failed check, is no new round."""

import sqlite3

from moshpit.flow import merge_guard
from moshpit.gates import approvals

SAME_WORK = ("retry review", "resume")  # moves by a person that go on with the round and send nothing back


def verdict(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """What the task's latest review said, or None without one."""
    row = c.execute("SELECT verdict FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
                    (pid, tid)).fetchone()
    return row["verdict"] if row else None


def _reported(c: sqlite3.Connection, pid: str, tid: str) -> int:
    return c.execute("SELECT COALESCE(MAX(id), 0) FROM audit_event WHERE project_id = ? AND object_id = ?"
                     " AND action = 'reported review'", (pid, tid)).fetchone()[0]


def approved(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The latest review approved, and no new round began after it."""
    if verdict(c, pid, tid) != "approve":
        return False
    return not c.execute(
        "SELECT 1 FROM audit_event e WHERE e.project_id = ? AND e.id > ? AND ((e.object_id = ? AND e.action ="
        " 'changed task status' AND e.actor_type != 'moshpit' AND json_extract(e.detail, '$.from') IN ('review', 'stuck')"
        " AND json_extract(e.detail, '$.to') IN ('building', 'ready') AND json_extract(e.detail, '$.via') NOT IN (?, ?))"
        " OR (e.action = 'rejected approval' AND EXISTS (SELECT 1 FROM approval a WHERE a.project_id = e.project_id AND"
        " a.id = e.object_id AND a.task_id = ? AND a.gate = 'merge'))) LIMIT 1",
        (pid, _reported(c, pid, tid), tid, *SAME_WORK, tid)).fetchone()


def reviewed_commit(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """The commit the task's latest review read, or None when it is not stored. A run that goes on from another one (a
    resume, a handoff) reads the commit of the first."""
    row = c.execute(
        "WITH RECURSIVE chain(id) AS (SELECT * FROM (SELECT run_id FROM review WHERE project_id = ? AND task_id = ?"
        " ORDER BY rowid DESC LIMIT 1) UNION SELECT COALESCE(r.resumed_from, r.handoff_from) FROM run r"
        " JOIN chain ON r.id = chain.id WHERE r.project_id = ?)"
        " SELECT json_extract(detail, '$.commit') AS sha FROM audit_event WHERE project_id = ? AND object_id = ?"
        " AND action = 'started review' AND json_extract(detail, '$.run') IN (SELECT id FROM chain)"
        " ORDER BY id DESC LIMIT 1", (pid, tid, pid, pid, tid)).fetchone()
    return row["sha"] if row else None


def changes_since(c: sqlite3.Connection, project: dict, tid: str, main_sha: str, head: str) -> dict:
    """What the merge gate carries about the changes since the review; {} when there are none, or no review."""
    if verdict(c, project["id"], tid) is None:
        return {}
    return merge_guard.since_review(project["repo_path"], main_sha, reviewed_commit(c, project["id"], tid), head)


def merge_left(c: sqlite3.Connection, pid: str, tid: str, commit: str) -> bool:
    """The approval counts, and nothing came of it: no merge gate was raised since the task came into review with it, or one
    has a yes and the merge neither happened nor said why (a refused one waits on its card), or the yes was for an earlier
    commit, or the open one still is."""
    if not approved(c, pid, tid):
        return False
    since = max(_reported(c, pid, tid), c.execute(
        "SELECT COALESCE(MAX(id), 0) FROM audit_event WHERE project_id = ? AND object_id = ? AND action = 'changed task status'"
        " AND json_extract(detail, '$.to') = 'review'", (pid, tid)).fetchone()[0])
    gate = c.execute("SELECT a.id, a.status, json_extract(a.payload, '$.head') AS head FROM approval a JOIN audit_event e"
                     " ON e.project_id = a.project_id AND e.object_id = a.id AND e.action = 'raised approval'"
                     " WHERE a.project_id = ? AND a.task_id = ? AND a.gate = 'merge' AND e.id > ?"
                     " ORDER BY e.id DESC LIMIT 1", (pid, tid, since)).fetchone()
    if not gate or gate["status"] not in ("open", "approved"):
        return not gate
    return gate["head"] != commit or gate["status"] == "approved" and not c.execute(
        "SELECT 1 FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ? AND json_extract(detail, '$.step') = ?",
        (pid, gate["id"], approvals.STEP_FAILED, approvals.MERGE_STEP)).fetchone()
