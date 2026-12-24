"""A task folder with its own `.git`: how it is made and removed, and what the project keeps for it. No flow uses it yet."""

import os
import shutil

import pytest

from moshpit import gitsafe, sandbox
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
    tag = run_git(repo, "rev-parse", "refs/tags/v1")  # annotated: the tag object needs a ref
    assert refs(repo, "refs/moshpit") == {"refs/moshpit/base/T-1": main, f"refs/moshpit/kept/T-1/{tag}": tag}
    assert str(wt.path) not in run_git(repo, "worktree", "list") and run_git(repo, "status", "--porcelain") == ""


def test_work_in_the_folder_leaves_the_projects_git_dir_unchanged(repo, tmp_path, monkeypatch):
    index = (repo / ".git/index").read_bytes()
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))  # what moshpit inherited is not used
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git/index"))
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "config"))  # `git config` would write there
    wt = WorktreeManager(repo).create_own("T-1")
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_INDEX_FILE")
    monkeypatch.delenv("GIT_CONFIG")
    assert run_git(wt.path, "config", "--local", "user.name") == "moshpit" and not (tmp_path / "config").exists()
    assert not (tmp_path / "elsewhere").exists() and (repo / ".git/index").read_bytes() == index
    assert run_git(wt.path, "status", "--porcelain") == ""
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
    assert not (repo / ".git/moshpit/new/T-1").exists()


def around(monkeypatch, name, word, then):
    """Run `then` right after moshpit's own git call that has `word` among its words."""
    real = getattr(gitsafe, name)

    def run(where, *args, **more):
        done = real(where, *args, **more)
        if word in args:
            then()
        return done

    monkeypatch.setattr(gitsafe, name, run)


def fail():
    raise OSError(5, "injected")


@pytest.mark.parametrize("planted", ["base/T-1", "kept/T-1/{tip}"])
def test_a_planted_symbolic_ref_never_moves_main(repo, planted):
    first = run_git(repo, "rev-parse", "main")
    tip = commit(repo, "a.txt")
    m = WorktreeManager(repo)
    m.create_own("T-1")
    newer = commit(repo, "b.txt")
    run_git(repo, "symbolic-ref", "refs/moshpit/" + planted.format(tip=tip), "refs/heads/main")
    m.set_base("T-1", first)
    assert refs(repo)["refs/heads/main"] == newer and refs(repo)["refs/moshpit/base/T-1"] == first


def test_dropping_the_kept_refs_never_deletes_main(repo, monkeypatch):
    main = run_git(repo, "rev-parse", "main")
    run_git(repo, "checkout", "-q", "--detach")
    run_git(repo, "symbolic-ref", "refs/moshpit/kept/T-1/x", "refs/heads/main")
    around(monkeypatch, "run_new", "reset", fail)
    with pytest.raises(WorktreeError):
        WorktreeManager(repo).create_own("T-1")
    assert refs(repo) == {"refs/heads/main": main}


@pytest.mark.parametrize("target", ["refs/heads/main", "refs/heads/evil"])
def test_a_task_branch_that_is_a_symbolic_ref_is_refused(repo, target):
    run_git(repo, "symbolic-ref", "refs/heads/task/T-1", target)
    before = refs(repo, "refs/heads/main")
    with pytest.raises(WorktreeError, match="task/T-1 in the project is a symbolic ref"):
        WorktreeManager(repo).create_own("T-1")
    assert refs(repo, "refs/heads/main") == before and "refs/heads/evil" not in refs(repo)
    assert run_git(repo, "symbolic-ref", "refs/heads/task/T-1") == target


def test_git_never_runs_on_a_git_dir_inside_the_worktree_dir(repo, monkeypatch):
    m = WorktreeManager(repo)
    used, real = [], gitsafe.run_new
    (repo / ".git/moshpit/new/T-1/.git/hooks").mkdir(parents=True)  # what a crash left
    (repo / ".git/moshpit/new/T-1/.git/hooks/old").write_text("x\n")
    monkeypatch.setattr(gitsafe, "run_new", lambda where, *a, **k: used.append(where) or real(where, *a, **k))
    path = m.create_own("T-1").path
    assert used and not [d for d in used if d.is_relative_to(m.root)]
    assert run_git(path, "config", "--local", "core.bare") == "false" and run_git(path, "status", "--porcelain") == ""
    assert "core.worktree" not in run_git(path, "config", "--local", "--list")
    assert not (repo / ".git/moshpit/new/T-1").exists() and not (path / ".git/hooks").exists()


def test_a_folder_that_somebody_else_made_meanwhile_is_left_alone(repo, monkeypatch):
    m = WorktreeManager(repo)

    def other():
        m.path_for("T-1").mkdir(exist_ok=True)  # runs after each update-ref, the cleanup's too
        (m.path_for("T-1") / "theirs").write_text("x\n")

    around(monkeypatch, "run", "update-ref", other)
    with pytest.raises(WorktreeError, match="could not make"):
        m.create_own("T-1")
    assert (m.path_for("T-1") / "theirs").exists() and set(refs(repo)) == {"refs/heads/main"}


def test_the_persons_template_hooks_are_not_copied(repo, tmp_path, monkeypatch):
    hooks = tmp_path / "home/template/hooks"
    hooks.mkdir(parents=True)
    (hooks / "post-checkout").write_text("#!/bin/sh\n")
    (tmp_path / "home/.gitconfig").write_text(f"[init]\n\ttemplateDir = {hooks.parent}\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert not (WorktreeManager(repo).create_own("T-1").path / ".git/hooks").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes anything")
@pytest.mark.parametrize("damage", ["locked file", "linked worktree dir", "linked folder", "moved branch"])
def test_a_create_that_cannot_be_undone_keeps_what_the_leftover_needs(repo, tmp_path, monkeypatch, damage):
    m = WorktreeManager(repo)
    other = tmp_path / "other"
    other.mkdir()
    theirs = run_git(repo, "commit-tree", "-m", "theirs", "HEAD^{tree}")

    def spoil():
        path = m.path_for("T-1")
        if damage == "locked file":
            (path / "locked/sub").mkdir(parents=True)
            (path / "locked").chmod(0o500)
        elif damage == "linked worktree dir":
            m.root.rename(other / "root")
            m.root.symlink_to(other / "root")
        elif damage == "linked folder":
            path.rename(tmp_path / "moved")
            path.symlink_to(other)
            return
        else:
            run_git(repo, "update-ref", "refs/heads/task/T-1", theirs)
        fail()

    around(monkeypatch, "run_new", "reset", spoil)
    try:
        with pytest.raises(WorktreeError):
            m.create_own("T-1")
    finally:
        if (m.path_for("T-1") / "locked").exists():
            (m.path_for("T-1") / "locked").chmod(0o700)
    assert "refs/heads/task/T-1" in refs(repo) and not (other / ".git").exists()
    if damage == "moved branch":
        assert refs(repo)["refs/heads/task/T-1"] == theirs and not m.path_for("T-1").exists()
    else:
        assert "refs/moshpit/base/T-1" in refs(repo)


def test_tags_stay_whole_in_the_folder_after_the_project_drops_and_prunes_them(repo):
    run_git(repo, "tag", "-a", "v1", "-m", "v1")  # annotated, on main: the tag object has no other ref
    run_git(repo, "checkout", "-qb", "release")
    commit(repo, "r.txt")
    run_git(repo, "tag", "v9")  # off main
    run_git(repo, "checkout", "-q", "main")
    path = WorktreeManager(repo).create_own("T-1").path
    run_git(repo, "tag", "-d", "v1", "v9")
    run_git(repo, "branch", "-qD", "release")
    prune(repo)
    run_git(path, "log", "--all", "--oneline")
    run_git(path, "gc", "-q")


def test_a_sha256_project_gets_a_task_folder(tmp_path):
    repo = tmp_path / "sha256"
    run_git(tmp_path, "init", "-q", "-b", "main", "--object-format=sha256", str(repo))
    head = commit(repo, "a.txt")
    wt = WorktreeManager(repo).create_own("T-1")
    assert wt.head == head and run_git(wt.path, "rev-parse", "HEAD") == head


def test_a_shallow_project_is_refused_with_the_way_out(repo, tmp_path):
    commit(repo, "a.txt")
    shallow = tmp_path / "shallow"
    run_git(tmp_path, "clone", "-q", "--depth=1", repo.as_uri(), str(shallow))
    with pytest.raises(WorktreeError, match="git fetch --unshallow"):
        WorktreeManager(shallow).create_own("T-1")
    assert set(refs(shallow, "refs/heads")) == {"refs/heads/main"} and not (shallow / ".worktrees").exists()


def test_remove_follows_no_link_put_in_place_of_the_worktree_dir(repo, tmp_path):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    m.root.rename(tmp_path / "moved")
    m.root.symlink_to(tmp_path / "moved")
    with pytest.raises(WorktreeError, match="could not remove"):
        m.remove_own("T-1")
    assert (tmp_path / "moved/T-1/.git").is_dir() and "refs/moshpit/base/T-1" in refs(repo)


@pytest.mark.parametrize("case", ["renamed project", "damaged worktree entry", "a folder moshpit did not make"])
def test_remove_deletes_only_a_folder_it_made(repo, tmp_path, case):
    m = WorktreeManager(repo)
    if case == "a folder moshpit did not make":
        m.path_for("T-1").mkdir(parents=True)
    else:
        m.create("T-1")
    (m.path_for("T-1") / "work").write_text("x\n")
    if case == "renamed project":
        m = WorktreeManager(repo.rename(tmp_path / "renamed"))
    elif case == "damaged worktree entry":
        (repo / ".git/worktrees/T-1/gitdir").write_text("garbage\n")
    with pytest.raises(WorktreeError, match="not a task folder moshpit made"):
        m.remove_own("T-1", delete_branch=True)
    assert (m.path_for("T-1") / "work").exists()


@pytest.mark.parametrize("ref", ["refs/moshpit/base/T-1", "refs/moshpit/kept/T-1/x", "refs/heads/task/T-1"])
def test_remove_never_deletes_what_a_symbolic_ref_points_to(repo, ref):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    main = run_git(repo, "rev-parse", "main")
    run_git(repo, "checkout", "-q", "--detach")
    run_git(repo, "symbolic-ref", ref, "refs/heads/main")
    m.remove_own("T-1", delete_branch=True)
    assert refs(repo) == {"refs/heads/main": main}


def test_remove_keeps_a_branch_that_is_checked_out_in_the_project(repo):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    run_git(repo, "checkout", "-q", "task/T-1")
    with pytest.raises(WorktreeError, match="git branch -D task/T-1 failed"):
        m.remove_own("T-1", delete_branch=True)
    assert set(refs(repo)) == {"refs/heads/main", "refs/heads/task/T-1"} and not m.path_for("T-1").exists()


def test_remove_leaves_a_branch_named_below_the_task_branch(repo):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    run_git(repo, "branch", "-qD", "task/T-1")
    run_git(repo, "branch", "task/T-1/mine")
    m.remove_own("T-1", delete_branch=True)
    assert set(refs(repo)) == {"refs/heads/main", "refs/heads/task/T-1/mine"}


def test_a_second_remove_finishes_after_a_branch_that_could_not_be_deleted(repo):
    m = WorktreeManager(repo)
    m.create_own("T-1")
    lock = repo / ".git/refs/heads/task/T-1.lock"
    lock.write_text("")
    with pytest.raises(WorktreeError, match="git branch"):
        m.remove_own("T-1", delete_branch=True)
    lock.unlink()
    m.remove_own("T-1", delete_branch=True)
    assert set(refs(repo)) == {"refs/heads/main"}


def test_the_kept_ref_of_a_tag_never_moves_main(repo):
    main = run_git(repo, "rev-parse", "main")
    off = run_git(repo, "commit-tree", "-p", main, "-m", "off main", "HEAD^{tree}")
    run_git(repo, "tag", "v9", off)
    run_git(repo, "tag", "v9-again", off)  # one ref for both
    run_git(repo, "checkout", "-q", "--detach")
    run_git(repo, "symbolic-ref", f"refs/moshpit/kept/T-1/{off}", "refs/heads/main")
    WorktreeManager(repo).create_own("T-1")
    assert refs(repo)["refs/heads/main"] == main and refs(repo)[f"refs/moshpit/kept/T-1/{off}"] == off


def test_a_project_command_in_the_folder_reads_the_borrowed_history_and_writes_no_git(repo, monkeypatch):
    """Setup and the mobile check run like this: real bubblewrap."""
    folder = WorktreeManager(repo).create_own("T-1").path
    (repo / "bin").mkdir()  # a PATH folder of the project stays hidden, as it does from a worktree
    monkeypatch.setenv("PATH", f"{repo / 'bin'}{os.pathsep}{os.environ['PATH']}")
    script = ('git log -1 --format=%s && echo x > made && ! test -e "$1/config" && test -d "$1/objects" '
              '&& ! touch "$1/objects/x" 2>/dev/null && ! touch .git/x 2>/dev/null && ! test -e "$1/../bin"')

    r = sandbox.run_project_command(["sh", "-c", script, "sh", str(repo / ".git")], kind="setup", cwd=folder,
                                    repo=repo, timeout=60, network="none")

    assert (r.returncode, r.stdout) == (0, "init\n"), r.stderr
    assert (folder / "made").exists()


@pytest.mark.parametrize("linked", [".git/objects", ".git"])
def test_borrowed_objects_are_never_reached_through_a_link(repo, tmp_path, linked):
    folder = WorktreeManager(repo).create_own("T-1").path
    os.rename(repo / linked, tmp_path / "elsewhere")
    (repo / linked).symlink_to(tmp_path / "elsewhere")

    with pytest.raises(sandbox.BindRefused, match="through a link"):
        sandbox.borrowed_objects(folder, repo)
    assert sandbox.borrowed_objects(repo, repo) is None  # the main folder itself borrows nothing


def test_only_a_task_folder_of_the_project_borrows_its_objects(repo, tmp_path):
    worktree = WorktreeManager(repo).create("T-1").path
    assert [sandbox.borrowed_objects(d, repo) for d in (worktree, repo, tmp_path)] == [None, None, None]
    (tmp_path / "plain" / "sub").mkdir(parents=True)  # a project that is no git repo has nothing to lend
    assert sandbox.borrowed_objects(tmp_path / "plain" / "sub", tmp_path / "plain") is None
