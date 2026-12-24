"""A task folder with its own `.git`: how it is made and removed, and what the project keeps for it. No flow uses it yet."""

import os
import shutil

import pytest

from moshpit.worktree import WorktreeError, WorktreeManager
from tests.conftest import run_git


def refs(repo, under="refs"):
    return dict(line.split()[::-1] for line in run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)",
                                                      under).splitlines())


def tree(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def commit(repo, name, text="x\n"):
    (repo / name).write_text(text)
    run_git(repo, "add", name)
    run_git(repo, "commit", "-qm", name)
    return run_git(repo, "rev-parse", "HEAD")


def test_the_folder_has_its_own_git_dir_with_the_projects_main_and_tags(repo):
    run_git(repo, "tag", "-a", "v1", "-m", "v1")
    commit(repo, "a.txt")
    run_git(repo, "tag", "v2")
    run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    main = run_git(repo, "rev-parse", "main")
    wt = WorktreeManager(repo).create_own("T-1")
    assert (wt.path, wt.branch, wt.head) == ((repo / ".worktrees" / "T-1").resolve(), "task/T-1", main)
    assert (wt.path / ".git").is_dir() and (wt.path / "a.txt").read_text() == "x\n"
    assert (wt.path / ".git/objects/info/alternates").read_text() == f"{repo.resolve()}/.git/objects\n"
    assert run_git(wt.path, "count-objects", "-v").splitlines()[0] == "count: 0"  # nothing copied
    assert run_git(wt.path, "status", "--porcelain") == "" and run_git(wt.path, "remote") == ""
    assert run_git(wt.path, "symbolic-ref", "HEAD") == "refs/heads/task/T-1"
    assert refs(wt.path) == {**refs(repo, "refs/tags"), "refs/heads/main": main, "refs/heads/task/T-1": main,
                             "refs/remotes/origin/main": run_git(repo, "rev-parse", "origin/main")}
    assert refs(repo, "refs/heads/task") == {"refs/heads/task/T-1": main}
    assert refs(repo, "refs/moshpit") == {"refs/moshpit/base/T-1": main}
    assert str(wt.path) not in run_git(repo, "worktree", "list") and run_git(repo, "status", "--porcelain") == ""


def test_work_in_the_folder_leaves_the_projects_git_dir_unchanged(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))  # one that moshpit inherited is not used
    wt = WorktreeManager(repo).create_own("T-1")
    monkeypatch.delenv("GIT_DIR")
    assert not (tmp_path / "elsewhere").exists()
    before = tree(repo / ".git")
    commit(wt.path, "b.txt")
    run_git(wt.path, "branch", "side")
    run_git(wt.path, "gc", "-q")
    assert tree(repo / ".git") == before


@pytest.mark.parametrize("name, email, want", [
    ("p1-po", "p1-po@noreply.invalid", ["p1-po", "p1-po@noreply.invalid"]),
    ("A Person", "person@example.com", ["moshpit", "moshpit@localhost"]),
])
def test_the_folder_gets_a_neutral_identity(repo, name, email, want):
    run_git(repo, "config", "user.name", name)
    run_git(repo, "config", "user.email", email)
    path = WorktreeManager(repo).create_own("T-1").path
    assert run_git(path, "config", "--local", "--get-regexp", "^user").splitlines() == [
        f"user.name {want[0]}", f"user.email {want[1]}"]


def test_what_the_project_excludes_locally_is_excluded_in_the_folder(repo):
    (repo / ".git/info/exclude").write_text("local.env\n")
    path = WorktreeManager(repo).create_own("T-1").path
    (path / "local.env").write_text("x\n")
    assert run_git(path, "status", "--porcelain") == ""


def prune(repo):
    run_git(repo, "reflog", "expire", "--expire=now", "--all")
    run_git(repo, "gc", "-q", "--prune=now")


def test_a_rewound_main_and_gc_leave_the_folder_whole(repo):
    first = run_git(repo, "rev-parse", "main")
    old_main = commit(repo, "a.txt")
    ahead = commit(repo, "b.txt")
    run_git(repo, "update-ref", "refs/remotes/origin/main", ahead)
    run_git(repo, "reset", "-q", "--hard", old_main)
    m = WorktreeManager(repo)
    path = m.create_own("T-1").path
    run_git(repo, "reset", "-q", "--hard", first)
    run_git(repo, "update-ref", "refs/remotes/origin/main", first)
    prune(repo)
    run_git(path, "fsck", "--connectivity-only")  # main, origin/main and the branch are all still there
    m.set_base("T-1", first)
    assert refs(repo, "refs/moshpit") == {
        "refs/moshpit/base/T-1": first, f"refs/moshpit/kept/T-1/{ahead}": ahead,
        f"refs/moshpit/kept/T-1/{old_main}": old_main}


def test_a_main_that_moved_forward_needs_no_extra_ref(repo):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    newer = commit(repo, "a.txt")
    m.set_base("T-1", newer)
    assert refs(repo, "refs/moshpit") == {"refs/moshpit/base/T-1": newer}


@pytest.mark.parametrize("delete_branch", [False, True])
def test_remove_deletes_the_folder_and_what_the_project_kept_for_it(repo, delete_branch):
    m = WorktreeManager(repo)
    path = m.create_own("T-1").path
    m.create_own("T-10")
    first = run_git(repo, "rev-parse", "main")
    m.set_base("T-1", commit(repo, "a.txt"))
    m.set_base("T-1", first)  # rewound: one kept ref
    (path / "uncommitted").write_text("x\n")
    m.remove_own("T-1", delete_branch=delete_branch)
    assert not path.exists() and set(refs(repo, "refs/moshpit")) == {"refs/moshpit/base/T-10"}
    assert ("refs/heads/task/T-1" in refs(repo)) is not delete_branch
    assert m.path_for("T-10").exists()


def test_remove_finishes_when_the_folder_is_already_gone(repo):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    shutil.rmtree(m.root)
    m.remove_own("T-1")
    assert refs(repo, "refs/moshpit") == {}


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes anything")
def test_remove_keeps_the_refs_while_the_folder_cannot_be_removed(repo):
    m = WorktreeManager(repo)
    path = m.create_own("T-1").path
    (path / "locked").mkdir()
    (path / "locked/file").write_text("x\n")
    (path / "locked").chmod(0o500)
    try:
        with pytest.raises(WorktreeError, match="could not remove"):
            m.remove_own("T-1", delete_branch=True)
        assert set(refs(repo, "refs/moshpit")) == {"refs/moshpit/base/T-1"} and "refs/heads/task/T-1" in refs(repo)
    finally:
        (path / "locked").chmod(0o700)


def test_remove_leaves_a_worktree_alone(repo):
    m = WorktreeManager(repo)
    path = m.create("T-1").path
    with pytest.raises(WorktreeError, match="is a worktree"):
        m.remove_own("T-1", delete_branch=True)
    assert (path / "README.md").exists() and "refs/heads/task/T-1" in refs(repo)


@pytest.mark.parametrize("task_id", ["", ".", "..", "a/b", "../x", "-x", "a b"])
def test_a_task_id_that_is_not_one_plain_name_is_refused(repo, task_id):
    m = WorktreeManager(repo)
    for call in (m.create_own, m.remove_own, lambda t: m.set_base(t, "HEAD")):
        with pytest.raises(WorktreeError, match="task id"):
            call(task_id)
    assert set(refs(repo)) == {"refs/heads/main"} and (repo / "README.md").exists()


def test_create_refuses_a_bad_worktree_dir(repo):
    with pytest.raises(WorktreeError, match="worktree_dir"):
        WorktreeManager(repo, worktree_dir="../out").create_own("T-1")
    with pytest.raises(WorktreeError, match="worktree_dir"):
        WorktreeManager(repo, worktree_dir="../out").remove_own("T-1")


def test_create_keeps_what_is_already_there(repo, tmp_path):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    with pytest.raises(WorktreeError, match="already exists"):
        m.create_own("T-1")
    assert "refs/moshpit/base/T-1" in refs(repo)
    old = commit(repo, "a.txt")
    run_git(repo, "branch", "task/T-2", old)
    run_git(repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(WorktreeError, match="task/T-2"):
        m.create_own("T-2")
    assert refs(repo)["refs/heads/task/T-2"] == old and not m.path_for("T-2").exists()
    (m.root / "T-3").symlink_to(tmp_path / "nowhere")
    with pytest.raises(WorktreeError, match="could not make"):
        m.create_own("T-3")
    assert (m.root / "T-3").is_symlink() and "refs/heads/task/T-3" not in refs(repo)


def test_a_create_that_fails_leaves_nothing(repo, tmp_path, monkeypatch):
    (repo / ".gitattributes").write_text("*.bin filter=boom\n")
    commit(repo, "data.bin")
    run_git(repo, "add", ".gitattributes")
    run_git(repo, "commit", "-qm", "attributes")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text('[filter "boom"]\n\tsmudge = false\n\trequired = true\n')
    monkeypatch.setenv("HOME", str(home))  # the person's own filters run at the checkout, as with a worktree
    m = WorktreeManager(repo)
    with pytest.raises(WorktreeError, match="git reset"):
        m.create_own("T-1")
    assert not m.path_for("T-1").exists() and set(refs(repo)) == {"refs/heads/main"}


def test_remove_follows_no_link_put_in_place_of_the_worktree_dir(repo, tmp_path):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    m.root.rename(tmp_path / "moved")
    m.root.symlink_to(tmp_path / "moved")
    with pytest.raises(WorktreeError, match="could not remove"):
        m.remove_own("T-1")
    assert (tmp_path / "moved/T-1/.git").is_dir() and "refs/moshpit/base/T-1" in refs(repo)
