"""The pure reads of moshpit.flow.stall, tested directly against a real schema database, without a server: the
restart counter looks only at the phase a task is in now, a broken audit row is skipped while the others still count,
and find leaves review tasks out when the project reviews by hand."""

import json

import pytest

from moshpit import db
from moshpit.flow import plan, stall

DEC = "2025-12-01T00:00:00Z"
JAN = "2026-01-01T00:00:00Z"
JAN15 = "2026-01-15T00:00:00Z"
FEB = "2026-02-01T00:00:00Z"
FEB15 = "2026-02-15T00:00:00Z"
MAR = "2026-03-01T00:00:00Z"
APR = "2026-04-01T00:00:00Z"


@pytest.fixture
def conn(tmp_path):
    """A database with the real schema (init_db) and two projects, so the reads are seen alone: no server, no run."""
    path = tmp_path / "stall.db"
    db.init_db(path)
    c = db.connect(path)
    for pid in ("demo", "other"):
        c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?, ?, ?, '/r', ?)",
                  (pid, f"u-{pid}", pid, JAN))
    c.commit()
    yield c
    c.close()


def audit(conn, action, tid, detail, project="demo", ts=FEB):
    conn.execute("INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
                 " detail, created_at) VALUES (?, ?, ?, 'moshpit', 'moshpit', ?, 'task', ?, ?, ?)",
                 (db.new_uid(), project, ts, action, tid, detail, ts))
    conn.commit()


def status_row(conn, tid, to, ts=FEB, project="demo"):
    """A 'changed task status' row, as the gates write it."""
    audit(conn, "changed task status", tid, json.dumps({"to": to}), project, ts)


def broken_status_row(conn, tid, ts=MAR, project="demo"):
    """A status row whose detail does not parse: a reader must skip it and carry on."""
    audit(conn, "changed task status", tid, "{not json", project, ts)


def restart_row(conn, tid, ts=FEB, project="demo"):
    audit(conn, stall.RESTARTED, tid, "{}", project, ts)


def task(conn, tid, status, project="demo", created_at=JAN, role_id=None):
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at)"
                 " VALUES (?, ?, ?, 'build', ?, ?, ?, ?, 'test', ?)",
                 (project, tid, f"u-{project}-{tid}", f"{tid} task", status, role_id, f"moshpit/{tid}",
                  created_at))
    conn.commit()


def review_row(conn, tid, ts, project="demo", verdict="approve"):
    conn.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                 " VALUES (?, ?, ?, NULL, ?, 's', '[]', ?)", (project, f"rv-{project}-{tid}", tid, verdict, ts))
    conn.commit()


# 1. restarts_in_phase: the phase the task is in now ---------------------------------------------------

def test_restarts_count_only_after_the_last_move_into_the_status(conn):
    """A restart before the last move into the status belongs to an earlier phase and does not count. A restart
    written right after the move (the very next audit row) is the first of the new phase."""
    task(conn, "T-1", "building")
    status_row(conn, "T-1", "building", ts=JAN)   # the first move into building
    restart_row(conn, "T-1", ts=FEB)               # a restart in that phase
    status_row(conn, "T-1", "review", ts=MAR)      # moved on to review
    restart_row(conn, "T-1", ts=MAR)               # a restart in the review phase
    status_row(conn, "T-1", "building", ts=APR)    # sent back: a new building phase
    assert stall.restarts_in_phase(conn, "demo", "T-1", "building") == 0  # none in the new phase yet
    restart_row(conn, "T-1", ts=APR)               # the next audit row after the move
    assert stall.restarts_in_phase(conn, "demo", "T-1", "building") == 1
    assert stall.restarts_in_phase(conn, "demo", "T-1", "review") == 2  # the review phase keeps its own count


def test_the_counter_reads_one_tasks_own_rows_only(conn):
    """Rows of another task never enter the count, and a task without restart rows counts none."""
    task(conn, "T-1", "building")
    task(conn, "T-2", "building")
    task(conn, "T-3", "building")
    task(conn, "T-4", "building")
    status_row(conn, "T-1", "building", ts=JAN)    # rid 1: T-1's move into building
    restart_row(conn, "T-1", ts=FEB)                # rid 2: T-1's restart in that phase
    status_row(conn, "T-2", "building", ts=MAR)    # rid 3: another task's newer move
    restart_row(conn, "T-2", ts=MAR)                # rid 4: another task's restart
    restart_row(conn, "T-4", ts=APR)                # rid 5: T-4's own restart
    status_row(conn, "T-4", "building", ts=APR, project="other")  # rid 6: the same task id in another project
    restart_row(conn, "T-4", ts=APR, project="other")  # rid 7: that project's restart, not this one's
    assert stall.restarts_in_phase(conn, "demo", "T-1", "building") == 1
    assert stall.restarts_in_phase(conn, "demo", "T-2", "building") == 1
    assert stall.restarts_in_phase(conn, "demo", "T-3", "building") == 0  # no rows at all
    assert stall.restarts_in_phase(conn, "demo", "T-4", "building") == 1  # its own restart, not the other project's row


def test_a_task_with_no_recorded_move_counts_every_restart(conn):
    """Without a 'changed task status' row into the status there is no phase boundary recorded, so every restart row
    counts; a move into another status is not a boundary for it."""
    task(conn, "T-1", "building")
    restart_row(conn, "T-1", ts=JAN)             # rid 1
    status_row(conn, "T-1", "review", ts=FEB)    # rid 2: a move, but not into building
    restart_row(conn, "T-1", ts=MAR)             # rid 3
    assert stall.restarts_in_phase(conn, "demo", "T-1", "building") == 2
    assert stall.restarts_in_phase(conn, "demo", "T-1", "review") == 1  # the move into review at rid 2 is its boundary


# 2. a broken audit row ----------------------------------------------------------------------------------

def test_a_broken_audit_row_is_skipped_and_the_others_still_count(conn):
    """A 'changed task status' row whose detail does not parse is skipped; the rows around it still decide. Here the
    newest row is broken, so without the skip the move into the current phase would be lost and an earlier restart
    would count."""
    task(conn, "T-1", "building")
    restart_row(conn, "T-1", ts=JAN)             # rid 1: a restart of an earlier phase
    status_row(conn, "T-1", "building", ts=FEB)  # rid 2: the move into the current phase
    broken_status_row(conn, "T-1", ts=MAR)       # rid 3: the newest row, detail "{not json"
    restart_row(conn, "T-1", ts=APR)             # rid 4: a restart after the move
    assert stall.restarts_in_phase(conn, "demo", "T-1", "building") == 1  # rid 4 only: rid 1 is the earlier phase


# 3. find ---------------------------------------------------------------------------------------------

def test_find_lists_stalled_tasks_and_drops_review_tasks_when_the_project_reviews_by_hand(conn):
    """find is what the Your move card, the Stalled panel and the stalled pass all read: a stalled builder and a
    stalled review task come out with their kind, role and hint; a covered task, another project and another status
    never do. review=False (auto review off) leaves review tasks out on purpose: they wait for a person."""
    task(conn, "T-B", "building", role_id="frontend-dev")
    conn.execute("UPDATE task SET agent_id = 'A-07' WHERE project_id = 'demo' AND id = 'T-B'")
    task(conn, "T-N", "building")    # no role and no agent: the default role
    task(conn, "T-R", "review")
    task(conn, "T-C", "review")      # covered: something works on it
    task(conn, "T-D", "done")
    task(conn, "T-X", "review", project="other")
    cov = {"T-C"}
    assert {s["id"]: s for s in stall.find(conn, "demo", cov, review=True)} == {
        "T-B": {"id": "T-B", "title": "T-B task", "status": "building", "kind": "builder_restart",
                "role": "frontend-dev", "agent_id": "A-07", "hint": "no builder is running"},
        "T-N": {"id": "T-N", "title": "T-N task", "status": "building", "kind": "builder_restart",
                "role": plan.DEFAULT_ROLE, "agent_id": None, "hint": "no builder is running"},
        "T-R": {"id": "T-R", "title": "T-R task", "status": "review", "kind": "review", "role": "reviewer",
                "agent_id": None, "hint": "no review is running"},
    }
    assert [s["id"] for s in stall.find(conn, "demo", cov, review=False)] == ["T-B", "T-N"]


def test_a_review_counts_only_after_the_last_move_into_review(conn):
    """A report that asked for changes belongs to the current round only when it is at or after the task's last move into
    review; one from before that move is an earlier round. An approval counts for the task, also from before the move. A task whose move was never recorded counts from its creation,
    so an older report does not count either. A broken audit row is skipped: an older valid move still sets the
    boundary, and another project's report for the same task id does not count."""
    task(conn, "T-1", "review", created_at=JAN)   # reported this round: not stalled
    task(conn, "T-2", "review", created_at=JAN)   # its report is from before the move: stalled
    task(conn, "T-3", "review", created_at=JAN)   # no audit rows: an older report does not count
    task(conn, "T-4", "review", created_at=JAN)   # newest row broken: the older move still sets the boundary
    task(conn, "T-5", "review", created_at=JAN)   # no report at all
    task(conn, "T-6", "review", created_at=JAN)   # approved before the move: not stalled
    status_row(conn, "T-1", "review", ts=FEB)     # rid 1
    review_row(conn, "T-1", FEB)                  # at the exact time of the move: this round is reported
    status_row(conn, "T-2", "review", ts=FEB)     # rid 2
    review_row(conn, "T-2", JAN15, verdict="changes")  # before the move: an earlier round
    review_row(conn, "T-2", FEB15, project="other")  # after the move, but of another project
    review_row(conn, "T-3", DEC, verdict="changes")  # before T-3's creation: not this round
    status_row(conn, "T-4", "review", ts=FEB)     # rid 3: the last valid move into review
    review_row(conn, "T-4", JAN15, verdict="changes")  # before rid 3: not this round
    broken_status_row(conn, "T-4", ts=MAR)        # rid 4: the newest row, not JSON: skipped
    status_row(conn, "T-5", "review", ts=MAR)     # rid 5: a newer move, of another task
    status_row(conn, "T-6", "review", ts=FEB)
    review_row(conn, "T-6", JAN15)
    assert [s["id"] for s in stall.find(conn, "demo", set(), review=True)] == ["T-2", "T-3", "T-4", "T-5"]