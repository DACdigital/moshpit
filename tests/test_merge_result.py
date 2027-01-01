"""An approved merge that does not happen: its approval says why and whether asking again can work, for as long as that
is true (moshpit.flow.service, moshpit.gates.approvals)."""

import shutil

import pytest

from moshpit.flow import merge, service
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.decide_failures import db_fails
from tests.flow_env import main_counts_as_checked, noop
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixture and helper)


def approved_one(f):
    """A built task whose review approved it."""
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "the review")
    return tid


@pytest.fixture
def gate(build_flow):  # noqa: F811
    """(flow, task id, approval id) of an open merge gate."""
    f = build_flow
    tid = approved_one(f)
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
    main_counts_as_checked(f, aid)
    f.ok(f.decide(aid))
    warning, retry = shown(f, aid)
    assert "conflicts with main" in warning and not retry and f.task(tid)["status"] == "stuck"
    assert f.post(f"/tasks/{tid}/merge").json()["error"]["code"] == "NOT_IN_REVIEW"
    assert shown(f, aid) == (warning, False)  # asking again does not replace the real reason


def test_a_newer_merge_gate_takes_the_retry_away(gate):
    f, tid, aid = gate
    f.script.on["backend-dev"] = noop
    run_git(f.repo / ".worktrees" / tid, "commit", "-q", "--allow-empty", "-m", "more")
    f.c.app.state.flow.auto_merge_request = True
    f.ok(f.decide(aid))  # the branch moved: a new gate opens after the checks of that commit
    f.until(lambda: f.approvals("merge"), "the new gate")
    warning, retry = shown(f, aid)
    new = f.approvals("merge")[0]["id"]
    assert "it opens when the checks" in warning and not retry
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
    ("GIT_FAILED", True), ("GIT_CONDITIONAL_INCLUDE", True), ("GIT_COMMONDIR", True),
    ("GIT_CONFIG_REFUSED", True), ("MERGE_SCAN_FAILED", True), ("CHECKS_REQUIRED", True), ("MERGE_CREDENTIAL", False),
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
    main_counts_as_checked(f, aid)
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


@pytest.mark.parametrize("during", [True, False], ids=["the entry appears during the merge", "the entry is there before"])
def test_a_merge_refused_for_a_conditional_include_keeps_its_card_until_it_merges(build_flow, monkeypatch, during):  # noqa: F811
    f = build_flow
    tid = approved_one(f)
    entry = "includeif.onbranch:task/**.path"
    if during:
        real, added = merge.git_bytes, []

        def git(repo, *args, **kwargs):
            r = real(repo, *args, **kwargs)
            if "--no-ff" in args and not added:
                added.append(run_git(f.repo, "config", entry, "other.cfg"))
            return r

        monkeypatch.setattr(merge, "git_bytes", git)
    aid = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    if not during:
        run_git(f.repo, "config", entry, "other.cfg")
    before = run_git(f.repo, "rev-parse", "main")
    reply = f.ok(f.decide(aid))["effects"]["merge"]
    assert reply["outcome"] == "failed" and reply["code"] == "GIT_CONDITIONAL_INCLUDE"
    assert ("main already has the merge commit" in reply["message"]) == during
    if during:
        assert run_git(f.repo, "log", "--format=%P", "-1", "main").split()[0] == before  # main has the merge commit
    else:
        assert run_git(f.repo, "rev-parse", "main") == before
    assert f.task(tid)["status"] == "review"

    def card():
        warning, retry = shown(f, aid)
        assert reply["message"] in (warning or "") and retry

    card()  # while git is not run here
    run_git(f.repo, "config", "--unset-all", entry)
    card()
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done"
    assert "not merged" not in (shown(f, aid)[0] or "")


def copy_of_the_git_folder(f, tmp_path):
    shutil.copytree(f.repo / ".git", tmp_path / "copy.git", symlinks=True)
    return tmp_path / "copy.git"


@pytest.mark.parametrize("names", ["nothing", "a copy whose branch differs"])
def test_a_merge_of_a_repo_with_a_commondir_file_says_so_and_can_be_retried(gate, tmp_path, names):
    f, tid, aid = gate
    before = run_git(f.repo, "rev-parse", "main")
    target = tmp_path / "nowhere"
    if names != "nothing":
        target = copy_of_the_git_folder(f, tmp_path)
        run_git(f.repo, f"--git-dir={target}", "update-ref", f"refs/heads/task/{tid}", before)
    (f.repo / ".git" / "commondir").write_text(f"{target}\n")
    reply = f.ok(f.decide(aid))["effects"]["merge"]
    assert reply["code"] == "GIT_COMMONDIR" and ".git/commondir" in reply["message"]
    warning, retry = shown(f, aid)
    assert reply["message"] in warning and retry
    (f.repo / ".git" / "commondir").unlink()
    assert run_git(f.repo, "rev-parse", "main") == before
    warning, retry = shown(f, aid)
    assert reply["message"] in warning and retry
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done"


@pytest.mark.parametrize("when", ["after the merge preview", "as git merges, and it stays", "as git merges, then it goes",
                                  "as git merges, and it names nothing"])
def test_a_commondir_file_that_appears_during_a_merge_leaves_the_task_open(gate, tmp_path, monkeypatch, when):
    f, tid, aid = gate
    before = run_git(f.repo, "rev-parse", "main")
    file = f.repo / ".git" / "commondir"
    plant = lambda: file.write_text(f"{tmp_path / 'nowhere' if when.endswith('nothing') else copy_of_the_git_folder(f, tmp_path)}\n")  # noqa: E731
    check, git = merge.merge_guard.check, merge.git_bytes

    def preview(*args, **kwargs):
        seen = check(*args, **kwargs)
        plant()
        return seen

    def merging(repo, *args, **kwargs):
        if "--no-ff" not in args:
            return git(repo, *args, **kwargs)
        plant()
        r = git(repo, *args, **kwargs)
        if when.endswith("goes"):
            file.unlink()
        return r

    if when == "after the merge preview":
        monkeypatch.setattr(merge.merge_guard, "check", preview)
    else:
        monkeypatch.setattr(merge, "git_bytes", merging)
    reply = f.ok(f.decide(aid))["effects"]["merge"]
    assert reply["outcome"] == "failed" and reply["code"] == "GIT_COMMONDIR"
    file.unlink(missing_ok=True)
    assert f.task(tid)["status"] == "review" and run_git(f.repo, "rev-parse", "main") == before
    if when == "after the merge preview":
        assert run_git(f.repo, "status", "--porcelain", "--untracked-files=no") == ""  # git merge never ran
