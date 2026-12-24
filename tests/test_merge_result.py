"""An approved merge that does not happen: its approval says why and whether asking again can work, for as long as that
is true (moshpit.flow.service, moshpit.gates.approvals)."""

import pytest

from moshpit.flow import service
from moshpit.gates.errors import GateError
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


def test_a_newer_merge_gate_for_the_same_commit_takes_the_retry_away(gate):
    f, tid, aid = gate
    in_the_way(f)
    f.ok(f.decide(aid))
    assert shown(f, aid)[1]
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    warning, retry = shown(f, aid)
    assert "add.py" in warning and not retry
    assert f.post(f"/tasks/{tid}/merge").json()["error"]["code"] == "GATE_REQUIRED"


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


def reworked(f, tid):
    """The builder adds a commit and the task is back in review."""
    run_git(f.repo / ".worktrees" / tid, "commit", "-q", "--allow-empty", "-m", "fix")
    set_status(f, tid, "review")


def set_status(f, tid, status):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE id = ?", (status, tid))
        c.commit()


@pytest.mark.parametrize("code, retry", [
    ("MERGE_BLOCKED", True), ("REPO_DIRTY", True), ("WRONG_BRANCH", True), ("MERGE_CHECK_ERROR", True),
    ("GIT_FAILED", True), ("GIT_CONDITIONAL_INCLUDE", True), ("GIT_COMMONDIR", True), ("MERGE_SCAN_FAILED", True), ("CHECKS_REQUIRED", True), ("MERGE_CREDENTIAL", False),
    ("MERGE_CONFLICT", False), ("MERGE_FAILED", False), ("MERGE_HYGIENE", False), ("HUMAN_ONLY", False), ("SOMETHING_NEW", False)])
def test_a_retry_is_offered_only_for_a_reason_the_person_can_clear_on_the_same_commit(gate, monkeypatch, code, retry):
    f, tid, aid = gate

    def refuse(*a, **k):
        raise GateError(409, code, "the reason")

    monkeypatch.setattr(service.merge, "merge_task", refuse)
    f.ok(f.decide(aid))
    said = "approved, but not merged: the reason"
    assert shown(f, aid) == (said, retry)
    set_status(f, tid, "stuck")
    assert shown(f, aid) == (said, False)
    set_status(f, tid, "review")
    assert shown(f, aid) == (said, retry)
    reworked(f, tid)
    assert shown(f, aid) == (None, False)  # the reason was about a commit that is no longer the branch


def test_a_conflict_offers_no_retry_after_the_rework(gate):
    f, tid, aid = gate
    (f.repo / "add.py").write_text("main's own version")
    run_git(f.repo, "add", "add.py")
    run_git(f.repo, "commit", "-q", "-m", "main's own add.py")
    f.ok(f.decide(aid))
    assert "conflicts with main" in shown(f, aid)[0]
    reworked(f, tid)
    assert shown(f, aid) == (None, False)


def test_a_branch_that_is_gone_offers_no_retry_and_the_list_still_loads(gate):
    f, tid, aid = gate
    in_the_way(f)
    f.ok(f.decide(aid))
    assert shown(f, aid)[1]
    run_git(f.repo, "update-ref", "-d", f"refs/heads/{f.task(tid)['branch']}")
    assert shown(f, aid) == (None, False)
    f.post(f"/tasks/{tid}/merge")
    warning, retry = shown(f, aid)
    assert warning.startswith("approved, but not merged: ") and not retry


def test_the_waiting_filter_gives_the_open_gates_and_the_merges_to_retry(gate):
    f, tid, aid = gate
    waiting = lambda: [a["id"] for a in f.ok(f.get("/approvals?waiting=true&inbox=false"))["items"]]  # noqa: E731
    assert waiting() == [aid]
    in_the_way(f)
    f.ok(f.decide(aid))
    assert waiting() == [aid]
    (f.repo / "add.py").unlink()
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert waiting() == []
    assert aid in [a["id"] for a in f.ok(f.get("/approvals"))["items"]]


@pytest.mark.parametrize("brought", [True, False], ids=["the merge brings the entry", "the entry is there before"])
def test_a_merge_refused_for_a_conditional_include_keeps_its_card_until_it_merges(build_flow, brought):  # noqa: F811
    f = build_flow
    tid = build_one(f)[0]
    # the automatic result first: it must not be stored after the one for the new commit
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["results"], "checks")
    if brought:
        run_git(f.repo, "config", "include.path", "../team.cfg")  # a file of the tree, here not yet there
        tree = f.repo / ".worktrees" / tid
        (tree / "team.cfg").write_text('[includeIf "onbranch:task/**"]\n\tpath = other.cfg\n')
        run_git(tree, "add", "team.cfg")
        run_git(tree, "commit", "-q", "-m", "team config")
        f.ok(f.post(f"/tasks/{tid}/checks/run"))  # for the new commit
    aid = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    if not brought:
        run_git(f.repo, "config", "includeif.onbranch:task/**.path", "other.cfg")
    before = run_git(f.repo, "rev-parse", "main")
    reply = f.ok(f.decide(aid))["effects"]["merge"]
    assert reply["outcome"] == "failed" and reply["code"] == "GIT_CONDITIONAL_INCLUDE"
    assert ("main already has the merge commit" in reply["message"]) == brought
    if brought:
        assert run_git(f.repo, "log", "--format=%P", "-1", "main").split()[0] == before  # main has the merge commit
    else:
        assert run_git(f.repo, "rev-parse", "main") == before
    assert f.task(tid)["status"] == "review"

    def card():
        warning, retry = shown(f, aid)
        assert reply["message"] in (warning or "") and retry

    card()  # while git is not run here
    run_git(f.repo, "config", "--unset-all", "include.path" if brought else "includeif.onbranch:task/**.path")
    card()
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done"
    assert "not merged" not in (shown(f, aid)[0] or "")


def test_a_merge_of_a_repo_with_a_commondir_file_says_so_and_can_be_retried(gate, tmp_path):
    f, tid, aid = gate
    before = run_git(f.repo, "rev-parse", "main")
    (f.repo / ".git" / "commondir").write_text(f"{tmp_path / 'nowhere'}\n")
    reply = f.ok(f.decide(aid))["effects"]["merge"]
    assert reply["code"] == "GIT_COMMONDIR" and ".git/commondir" in reply["message"]
    warning, retry = shown(f, aid)
    assert reply["message"] in warning and retry
    (f.repo / ".git" / "commondir").unlink()
    assert run_git(f.repo, "rev-parse", "main") == before and shown(f, aid)[1]
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done"
