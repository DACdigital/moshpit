import os

import pytest

from moshpit.worktree import WorktreeError, WorktreeManager
from tests.conftest import run_git

WORKTREE_DIR_REFUSED = "worktree_dir must be a relative path of plain folder names inside the repo"
WORKTREE_DIR_LINK = "worktree_dir has a link or a file in its path"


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


def test_setup_command_runs_in_worktree(repo):
    m = WorktreeManager(repo, setup_command="pwd > setup.out")
    wt = m.create("T-3")
    assert (wt.path / "setup.out").read_text().strip() == str(wt.path)


def test_failing_setup_command_raises(repo):
    m = WorktreeManager(repo, setup_command="echo boom >&2; exit 3")
    with pytest.raises(WorktreeError, match="boom"):
        m.create("T-4")


def test_custom_dir_and_missing_main(repo):
    m = WorktreeManager(repo, worktree_dir="wts")
    assert m.create("T-5").path.parent == (repo / "wts").resolve()
    with pytest.raises(WorktreeError):
        WorktreeManager(repo, main_branch="nope").create("T-6")


@pytest.mark.parametrize("value", [".worktrees", "wts", ".wt/sub", "a/b/c", "wts.d", "-dash"])
def test_a_plain_relative_worktree_dir_is_used_as_given(repo, value):
    wt = WorktreeManager(repo, worktree_dir=value).create("T-7")
    assert wt.path == (repo / value / "T-7").resolve() and (wt.path / "README.md").exists()


@pytest.mark.parametrize("value", [
    "/abs/wts", "/", "", ".", "..", "../out", "a/../../out", "a/..", "./wts", "wts/", "a//b", "a/./b", "a\0b",
])
def test_a_worktree_dir_that_is_not_plain_relative_names_is_refused(repo, tmp_path, value):
    """Absolute, empty, `.`, `..`, empty parts and NUL are refused for create and remove; nothing is made, and the
    message holds no path."""
    m = WorktreeManager(repo, worktree_dir=value)
    for call in (lambda: m.create("T-8"), lambda: m.remove("T-8")):
        with pytest.raises(WorktreeError) as err:
            call()
        assert str(err.value) == WORKTREE_DIR_REFUSED and str(tmp_path) not in str(err.value)
    assert not (repo / ".worktrees").exists() and len(run_git(repo, "worktree", "list").splitlines()) == 1


def test_a_worktree_dir_into_the_data_folder_is_refused(repo, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for value in (str(data / "wt"), "../" + data.name + "/wt", str(data)):
        with pytest.raises(WorktreeError, match="worktree_dir"):
            WorktreeManager(repo, worktree_dir=value).create("T-9")
    assert list(data.iterdir()) == []


@pytest.mark.parametrize("value", ["wt", "wt/sub", "wt/sub/deeper"])
def test_a_link_in_the_worktree_dir_is_refused(repo, tmp_path, value):
    """A link anywhere in the path (the dir itself or a parent) would carry the worktree outside the repo."""
    out = tmp_path / "outside"
    out.mkdir()
    (repo / "wt").symlink_to(out)
    with pytest.raises(WorktreeError) as err:
        WorktreeManager(repo, worktree_dir=value).create("T-10")
    assert str(err.value) == WORKTREE_DIR_LINK and str(tmp_path) not in str(err.value)
    assert list(out.iterdir()) == []


def test_a_link_one_level_down_is_refused_too(repo, tmp_path):
    out = tmp_path / "outside"
    out.mkdir()
    (repo / "wt").mkdir()
    (repo / "wt" / "sub").symlink_to(out)
    with pytest.raises(WorktreeError, match="link"):
        WorktreeManager(repo, worktree_dir="wt/sub/x").create("T-11")
    assert list(out.iterdir()) == []


def test_a_part_of_the_worktree_dir_that_cannot_be_looked_at_is_refused(repo, monkeypatch):
    """A part that denies access (EACCES, not 'missing') cannot be shown to be a plain folder: refused, and the
    message is the fixed sentence. The denial is made by the call, so it holds when the tests run as root."""
    real = os.lstat

    def lstat(path, *a, **k):
        if os.fspath(path).endswith("locked"):
            raise PermissionError(13, "denied")
        return real(path, *a, **k)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(WorktreeError) as err:
        WorktreeManager(repo, worktree_dir="locked/x").create("T-13")
    assert str(err.value) == WORKTREE_DIR_LINK


def test_a_file_in_the_way_of_the_worktree_dir_is_refused(repo):
    (repo / "wt").write_text("a file")
    with pytest.raises(WorktreeError, match="worktree_dir"):
        WorktreeManager(repo, worktree_dir="wt/sub").create("T-12")
