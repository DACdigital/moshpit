"""An approved merge that does not happen: its approval says why and whether asking again can work, for as long as that
is true (moshpit.flow.service, moshpit.gates.approvals)."""

import pytest

from tests.conftest import run_git
from tests.decide_failures import db_fails
from tests.flow_env import noop
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixture and helper)


@pytest.fixture
def gate(build_flow):  # noqa: F811
    """(flow, task id, approval id) of an open merge gate."""
    f = build_flow
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["results"], "checks")
    return f, tid, f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]


def shown(f, aid):
    """(warning, retry) of the approval, the same alone and in the list."""
    one = f.ok(f.get(f"/approvals/{aid}"))
    listed = next(a for a in f.ok(f.get("/approvals"))["items"] if a["id"] == aid)
    assert (one["decision_warning"], one["merge_retry"]) == (listed["decision_warning"], listed["merge_retry"])
    return one["decision_warning"], one["merge_retry"]


def in_the_way(f):
    (f.repo / "add.py").write_text("mine")
    return "add.py"


def uncommitted_change(f):
    (f.repo / "check.py").write_text("changed")
    return "uncommitted changes"


def other_branch(f):
    run_git(f.repo, "checkout", "-q", "-b", "elsewhere")
    return "check out main first"


@pytest.mark.parametrize("block, undo", [
    (in_the_way, lambda f: (f.repo / "add.py").unlink()),
    (uncommitted_change, lambda f: run_git(f.repo, "checkout", "--", "check.py")),
    (other_branch, lambda f: run_git(f.repo, "checkout", "-q", "main")),
], ids=["file in the way", "uncommitted change", "other branch"])
def test_a_merge_the_person_can_unblock_says_why_and_can_be_retried(gate, block, undo):
    f, tid, aid = gate
    assert shown(f, aid) == (None, False)
    why = block(f)
    f.ok(f.decide(aid))
    warning, retry = shown(f, aid)
    assert warning.startswith("approved, but not merged: ") and why in warning and retry
    assert str(f.repo) not in warning
    undo(f)
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert shown(f, aid) == (None, False)


def test_a_retry_that_fails_for_another_reason_shows_the_new_reason(gate):
    f, tid, aid = gate
    in_the_way(f)
    f.ok(f.decide(aid))
    (f.repo / "add.py").unlink()
    why = uncommitted_change(f)
    assert f.post(f"/tasks/{tid}/merge").status_code == 409
    warning, retry = shown(f, aid)
    assert why in warning and "add.py" not in warning and retry


def test_a_conflict_says_why_and_offers_no_retry(gate):
    f, tid, aid = gate
    (f.repo / "add.py").write_text("main's own version")
    run_git(f.repo, "add", "add.py")
    run_git(f.repo, "commit", "-q", "-m", "main's own add.py")
    f.ok(f.decide(aid))
    warning, retry = shown(f, aid)
    assert "conflicts with main" in warning and not retry and f.task(tid)["status"] == "stuck"
    assert f.post(f"/tasks/{tid}/merge").json()["error"]["code"] == "NOT_IN_REVIEW"
    assert shown(f, aid) == (warning, False)  # asking again does not replace the real reason


def test_a_newer_merge_gate_takes_the_retry_away(gate):
    f, tid, aid = gate
    f.script.on["backend-dev"] = noop
    run_git(f.repo / ".worktrees" / tid, "commit", "-q", "--allow-empty", "-m", "more")
    f.ok(f.decide(aid))  # the branch moved: a new gate is open
    warning, retry = shown(f, aid)
    new = f.approvals("merge")[0]["id"]
    assert new in warning and not retry
    assert shown(f, new) == (None, False)


def test_a_merge_asked_for_before_the_approval_leaves_no_warning(gate):
    f, tid, aid = gate
    assert f.post(f"/tasks/{tid}/merge").json()["error"]["code"] == "GATE_REQUIRED"
    assert shown(f, aid) == (None, False)


def test_a_second_merge_of_a_merged_task_leaves_no_warning(gate):
    f, tid, aid = gate
    f.ok(f.decide(aid))
    assert f.post(f"/tasks/{tid}/merge").json()["error"]["code"] == "NOT_IN_REVIEW"
    assert shown(f, aid) == (None, False)


def test_a_reason_that_cannot_be_stored_still_reaches_the_caller(gate):
    f, tid, aid = gate
    db_fails(f, "CREATE TRIGGER zz BEFORE INSERT ON audit_event WHEN NEW.action = 'decision step failed'"
                " BEGIN SELECT RAISE(ABORT, 'audit is full'); END;")
    why = in_the_way(f)
    merge = f.ok(f.decide(aid))["effects"]["merge"]
    assert merge["code"] == "MERGE_BLOCKED" and why in merge["message"]
    assert shown(f, aid) == (None, False)
