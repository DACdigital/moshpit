"""Whether a task has an approval that counts, and what came of it.

An approval is the last review round. It counts for the task, not for one commit: moshpit runs the checks on a later commit
and the merge goes on, and the merge gate shows what changed since the review. A new round begins only when the merge is
rejected, a review asks for changes, or somebody sends the task back. moshpit sending it back by itself, to bring main in or
to fix a failed check, is no new round."""

import sqlite3

from moshpit.flow import merge_guard, retry
from moshpit.gates import approvals

# moves by a person or the lead that go on with the round and send nothing back
SAME_WORK = ("retry review", "resume", "task restart", approvals.UNPARKED_VIA)


def _in_detail(key: str) -> str:
    """The SQL for a value in an audit row's detail: NULL when the detail is not JSON, so such a row is skipped."""
    return f"CASE WHEN json_valid(detail) THEN json_extract(detail, '$.{key}') END"


def verdict(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """What the task's latest review said, or None without one."""
    row = c.execute("SELECT verdict FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
                    (pid, tid)).fetchone()
    return row["verdict"] if row else None


def _round_began(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The audit row that ended the round before: the last reject of a merge or send-back by somebody. 0: none."""
    same = ", ".join("?" * len(SAME_WORK))
    # a rejection whose merge was asked again does not end the round, while the branch is at the refused commit
    head = None
    if c.execute("SELECT 1 FROM audit_event k JOIN approval a ON a.project_id = k.project_id AND a.id = k.object_id WHERE"
                 " k.project_id = ? AND a.task_id = ? AND k.action = ?", (pid, tid, retry.ASKED_AGAIN)).fetchone():
        at = c.execute("SELECT p.repo_path, t.branch FROM task t JOIN project p ON p.id = t.project_id WHERE"
                       " t.project_id = ? AND t.id = ?", (pid, tid)).fetchone()
        head = approvals.branch_commit(at["repo_path"], at["branch"])
    return c.execute(
        "SELECT COALESCE(MAX(e.id), 0) FROM audit_event e WHERE e.project_id = ? AND ((e.object_id = ? AND e.action ="
        f" 'changed task status' AND e.actor_type != 'moshpit' AND {_in_detail('from')} IN ('review', 'stuck')"
        f" AND {_in_detail('to')} IN ('building', 'ready') AND {_in_detail('via')} NOT IN ({same}))"
        " OR (e.action = 'rejected approval' AND EXISTS (SELECT 1 FROM approval a WHERE a.project_id = e.project_id AND"
        " a.id = e.object_id AND a.task_id = ? AND a.gate = 'merge' AND NOT (json_extract(a.payload, '$.head') IS ?"
        " AND EXISTS (SELECT 1 FROM audit_event k WHERE k.project_id = a.project_id AND k.object_id = a.id AND"
        " k.action = ?)))))", (pid, tid, *SAME_WORK, tid, head, retry.ASKED_AGAIN)).fetchone()[0]


def _started(c: sqlite3.Connection, pid: str, tid: str, run: str) -> tuple[int, str | None]:
    """The last audit row before the commit of this run's review was read, and that commit; (0, None) when not stored. A run
    that goes on from another one (a resume, a handoff) has no such row of its own, unless it was asked for a new review."""
    row = c.execute(
        "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT COALESCE(r.resumed_from, r.handoff_from) FROM run r"
        " JOIN chain ON r.id = chain.id WHERE r.project_id = ?)"
        f" SELECT COALESCE({_in_detail('after')}, id) AS began, {_in_detail('commit')} AS sha FROM audit_event WHERE project_id = ? AND object_id = ?"
        f" AND action = 'started review' AND {_in_detail('run')} IN (SELECT id FROM chain)"
        " ORDER BY id DESC LIMIT 1", (run, pid, pid, tid)).fetchone()
    return (row["began"], row["sha"]) if row else (0, None)


def _of_round(c: sqlite3.Connection, pid: str, tid: str) -> tuple[str, str | None] | None:
    """(verdict, commit) of the latest review that was started in the round the task is in, or None."""
    return started_after(c, pid, tid, _round_began(c, pid, tid))


def started_after(c: sqlite3.Connection, pid: str, tid: str, began: int) -> tuple[str, str | None] | None:
    """(verdict, commit) of the latest review that was started after this audit row, or None. By the order of the rows, not
    by the time: a review of the round before can report late, and two rounds can fall into one second."""
    for r in c.execute("SELECT run_id, verdict FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC", (pid, tid)):
        at, commit = _started(c, pid, tid, r["run_id"])
        if at >= began:  # 0 >= 0: not stored, and no round ended yet
            return r["verdict"], commit
    return None


def approved(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The latest review of this round approved, and none has asked for changes since."""
    got = _of_round(c, pid, tid)
    return got is not None and got[0] == "approve" and verdict(c, pid, tid) != "changes"


def reviewed_commit(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """The commit that the latest review of this round read, or None when it is not stored."""
    got = _of_round(c, pid, tid)
    return got[1] if got else None


def _last_row(c: sqlite3.Connection, pid: str, obj: str, action: str) -> int:
    return c.execute("SELECT COALESCE(MAX(id), 0) FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?",
                     (pid, obj, action)).fetchone()[0]


def into_review(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The audit row of the task's last move into review; 0 when there is none."""
    return c.execute("SELECT COALESCE(MAX(id), 0) FROM audit_event WHERE project_id = ? AND object_id = ? AND action ="
                     f" 'changed task status' AND {_in_detail('to')} = 'review'", (pid, tid)).fetchone()[0]


def send_back_left(c: sqlite3.Connection, pid: str, tid: str) -> dict | None:
    """What sends this task in review back and has not done it: {"gate": its rejected merge gate} or {"review": True} for a
    latest review with changes. Both are stored before the task moves, so the end of the server can come between."""
    moved = _last_row(c, pid, tid, "changed task status")
    gate = c.execute("SELECT a.id FROM approval a JOIN audit_event e ON e.project_id = a.project_id AND e.object_id = a.id"
                     " AND e.action = 'rejected approval' WHERE a.project_id = ? AND a.task_id = ? AND a.gate = 'merge'"
                     " AND a.status = 'rejected' AND e.id > ? ORDER BY e.id DESC LIMIT 1", (pid, tid, moved)).fetchone()
    if gate:
        return {"gate": gate["id"]}
    return {"review": True} if verdict(c, pid, tid) == "changes" and _last_row(c, pid, tid, "reported review") > moved else None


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
    since = max(_last_row(c, pid, tid, "reported review"), into_review(c, pid, tid))
    gate = c.execute("SELECT a.id, a.status, a.decided_by, json_extract(a.payload, '$.head') AS head FROM approval a JOIN audit_event e"
                     " ON e.project_id = a.project_id AND e.object_id = a.id AND e.action = 'raised approval'"
                     " WHERE a.project_id = ? AND a.task_id = ? AND a.gate = 'merge' AND e.id > ?"
                     " ORDER BY e.id DESC LIMIT 1", (pid, tid, since)).fetchone()
    if gate and gate["status"] == "withdrawn" and gate["decided_by"] == "moshpit":
        return True  # closed for a newer commit whose own gate did not come: no answer of a person
    if not gate or gate["status"] not in ("open", "approved"):
        return not gate
    return gate["head"] != commit or gate["status"] == "approved" and not c.execute(
        f"SELECT 1 FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ? AND {_in_detail('step')} = ?",
        (pid, gate["id"], approvals.STEP_FAILED, approvals.MERGE_STEP)).fetchone()
