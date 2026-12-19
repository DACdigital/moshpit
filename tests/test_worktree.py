import pytest

from moshpit.worktree import WorktreeError, WorktreeManager
from tests.conftest import run_git
from tests.test_sandbox_network import fake_pasta  # noqa: F401  (fixture)


def test_create_list_remove(repo):
    m = WorktreeManager(repo)
    wt = m.create("T-1")
    assert wt.path == (repo / ".worktrees" / "T-1").resolve()
    assert wt.branch == "task/T-1" and (wt.path / "README.md").exists()
    assert wt.head == run_git(repo, "rev-parse", "main")
    assert [w.branch for w in m.list()] == ["task/T-1"]
    m.remove("T-1")
    assert m.list() == [] and not wt.path.exists()
    assert "task/T-1" in run_git(repo, "branch")  # branch kept by default


def test_remove_can_delete_branch(repo):
    m = WorktreeManager(repo)
    m.create("T-2")
    m.remove("T-2", delete_branch=True)
    assert "task/T-2" not in run_git(repo, "branch")


def test_worktree_dir_is_excluded_from_status(repo):
    WorktreeManager(repo).create("T-1")
    assert run_git(repo, "status", "--porcelain") == ""


def test_duplicate_create_fails(repo):
    m = WorktreeManager(repo)
    m.create("T-1")
    with pytest.raises(WorktreeError, match="already exists"):
        m.create("T-1")


def test_setup_command_runs_in_worktree(repo, fake_pasta):  # setup gets a user-mode network: a shim stands in for it
    m = WorktreeManager(repo, setup_command="pwd > setup.out")
    wt = m.create("T-3")
    assert (wt.path / "setup.out").read_text().strip() == str(wt.path)


def test_failing_setup_command_raises(repo, fake_pasta):
    m = WorktreeManager(repo, setup_command="echo boom >&2; exit 3")
    with pytest.raises(WorktreeError, match="boom"):
        m.create("T-4")


def test_custom_dir_and_missing_main(repo, tmp_path):
    m = WorktreeManager(repo, worktree_dir=str(tmp_path / "wts"))
    assert m.create("T-5").path.parent == (tmp_path / "wts").resolve()
    with pytest.raises(WorktreeError):
        WorktreeManager(repo, main_branch="nope").create("T-6")
