"""Take-over from a task folder with its own git dir; the sending side runs in the real sandbox. FAKE values only."""

import shutil
from pathlib import Path

import pytest

from moshpit import gitsafe, sandbox
from moshpit.flow import takeover
from moshpit.gates.errors import GateError
from tests.conftest import init_repo, run_git

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


class World:
    def __init__(self, tmp_path: Path, conn):
        self.conn, self.repo = conn, init_repo(tmp_path / "proj")
        self.data = tmp_path / "data"
        self.data.mkdir(mode=0o700)
        self.folder = self.repo / ".worktrees" / "t1"  # its own `.git`, which borrows the project's objects
        self.folder.mkdir(parents=True)
        run_git(self.folder, "init", "-q", "-b", "task/t1")
        (self.folder / ".git" / "objects" / "info" / "alternates").write_text(f"{self.repo}/.git/objects\n")
        self.first = run_git(self.repo, "rev-parse", "main")
        run_git(self.folder, "update-ref", "refs/heads/task/t1", self.first)
        run_git(self.folder, "reset", "-q", "--hard")

    def commit(self, name: str, text: str = "x\n", *args: str) -> str:
        (self.folder / name).write_text(text)
        run_git(self.folder, "add", name)
        run_git(self.folder, "commit", "-q", "-m", name, *args)
        return run_git(self.folder, "rev-parse", "HEAD")

    def take(self, task_id: str = "t1", **kw) -> str:
        project = {"id": "toy", "repo_path": str(self.repo), "main_branch": "main"}
        return takeover.take_over(self.conn, project, task_id, self.folder, data_dir=self.data, **kw)

    def ref(self, name: str) -> str:
        r = gitsafe.run(self.repo, "rev-parse", "--verify", "--quiet", name)
        return r.stdout.strip()

    def refused(self, category: str, **kw) -> None:
        was = self.ref("refs/heads/task/t1")
        with pytest.raises(takeover.TakeoverRefused) as e:
            self.take(**kw)
        assert e.value.category == category and str(self.repo) not in str(e.value)
        assert self.ref("refs/heads/task/t1") == was and self.ref("refs/moshpit/incoming/t1") == ""


@pytest.fixture
def w(tmp_path, conn) -> World:
    return World(tmp_path, conn)


def test_new_commits_move_the_project_branch_forward(w):
    head = w.commit("a.txt")
    assert w.take() == head
    assert w.ref("refs/heads/task/t1") == head and w.ref("refs/moshpit/incoming/t1") == ""
    later = w.commit("b.txt")
    assert w.take() == later and w.take() == later  # the second time nothing is left to fetch
    assert w.ref("refs/heads/task/t1") == later
    w.commit("b.txt", "y\n", "--amend", "--no-edit")
    w.refused("rewritten")


def test_what_a_crash_left_does_not_block_the_next_take_over(w):
    head = w.commit("a.txt")
    tree = run_git(w.repo, "rev-parse", "main^{tree}")
    run_git(w.repo, "update-ref", "refs/moshpit/incoming/t1", run_git(w.repo, "commit-tree", tree, "-m", "stale"))
    (w.repo / ".git" / "refs" / "moshpit" / "incoming" / "t1.lock").write_text("")
    assert w.take() == head


def test_the_refusals_that_need_no_hostile_folder(w):
    with pytest.raises(takeover.TakeoverRefused, match="cannot name a branch"):
        w.take("../x")
    with pytest.raises(takeover.TakeoverRefused, match="no commit could be read"):
        w.take("t2")
    w.commit("a.txt")
    w.refused("import_failed", timeout=0.001)
    run_git(w.repo, "update-ref", "refs/heads/task/t1/x", "main")  # the branch's own name is now a folder
    w.refused("import_failed")


def test_the_fetch_into_a_project_wants_a_checkout_with_no_conditional_include(tmp_path, w):
    head = w.commit("a.txt")

    def fetch(project: Path) -> None:
        gitsafe.fetch_import(project, w.folder, head, "refs/moshpit/incoming/t1", data_dir=w.data, into_project=True)

    with pytest.raises(gitsafe.AgentRepoRefused):
        fetch(tmp_path)
    run_git(w.repo, "config", "includeIf.gitdir:/nowhere/.path", "x")
    with pytest.raises(GateError):
        fetch(w.repo)


def test_a_commit_with_no_history_of_main_is_refused(w):
    run_git(w.folder, "checkout", "-q", "--orphan", "other")
    w.commit("a.txt")
    run_git(w.folder, "branch", "-q", "-f", "task/t1", "other")
    w.refused("no_common_history")


@pytest.mark.parametrize("how", ["alternates", "objects_link", "branch_link", "commondir", "folder_link"])
def test_a_folder_that_leads_to_another_repo_brings_nothing_in(tmp_path, w, how):
    other = init_repo(tmp_path / "other")
    (other / "secret.txt").write_text("FAKE secret of another repo\n")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "secret")
    secret = run_git(other, "rev-parse", "HEAD")
    run_git(other, "branch", "task/t1")  # the other repo has a branch of the same name
    git_dir = w.folder / ".git"
    ref = git_dir / "refs" / "heads" / "task" / "t1"
    if how == "alternates":
        (git_dir / "objects" / "info" / "alternates").write_text(f"{other}/.git/objects\n")
        ref.write_text(secret + "\n")
    elif how == "objects_link":
        shutil.rmtree(git_dir / "objects")
        (git_dir / "objects").symlink_to(other / ".git" / "objects")
        ref.write_text(secret + "\n")
    elif how == "branch_link":
        ref.unlink()
        ref.symlink_to(other / ".git" / "refs" / "heads" / "main")
    elif how == "commondir":
        (git_dir / "commondir").write_text(f"{other}/.git\n")
    else:
        shutil.rmtree(w.folder)
        w.folder.symlink_to(other)
    with pytest.raises(takeover.TakeoverRefused):
        w.take()
    assert w.ref("refs/heads/task/t1") == "" and gitsafe.run(w.repo, "cat-file", "-e", secret).returncode != 0


def test_an_object_with_other_bytes_under_its_id_is_refused(w):
    w.commit("a.txt", "honest\n")
    blob = run_git(w.folder, "rev-parse", "HEAD:a.txt")
    path = w.folder / ".git" / "objects" / blob[:2] / blob[2:]
    (w.folder / "other").write_text("swapped\n")
    swapped = run_git(w.folder, "hash-object", "-w", "other")
    path.chmod(0o600)
    path.write_bytes((w.folder / ".git" / "objects" / swapped[:2] / swapped[2:]).read_bytes())
    w.refused("import_failed")


def test_programs_that_the_folder_or_a_project_hook_names_do_not_run(tmp_path, w):
    marker, prog = tmp_path / "ran", w.repo / ".git" / "hooks" / "reference-transaction"
    prog.write_text(f"#!/bin/sh\ntouch '{marker}'\n")  # also a hook of the project itself
    prog.chmod(0o755)
    head = w.commit("a.txt")
    with (w.folder / ".git" / "config").open("a") as f:
        f.write(f"[core]\n\tfsmonitor = {prog}\n\talternateRefsCommand = {prog}\n[uploadpack]\n\tpackObjectsHook = {prog}\n")
    assert w.take() == head
    assert not marker.exists()
