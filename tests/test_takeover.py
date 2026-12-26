"""Take-over from a task folder with its own git dir; the sending side runs in the real sandbox. FAKE values only."""

import contextlib
import io
import json
import shutil
import threading
from pathlib import Path

import pytest

from moshpit import db, gitsafe, sandbox
from moshpit.flow import merge, takeover
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.conftest import init_repo, run_git
from tests.waiting import until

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

    def take(self, task_id: str = "t1", bus=None, **kw) -> str:
        project = {"id": "toy", "repo_path": str(self.repo), "main_branch": "main"}
        return takeover.take_over(self.conn, bus, project, task_id, self.folder, data_dir=self.data, **kw)

    def ref(self, name: str) -> str:
        r = gitsafe.run(self.repo, "show-ref", "--verify", "--hash", name)  # this name and no other, as a tag would be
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


def gate(w: World, status: str, gid: str) -> None:
    w.conn.execute("PRAGMA foreign_keys=OFF")  # a bare gate row is enough here: no task or project flow
    w.conn.execute("INSERT OR IGNORE INTO project (id, name, repo_path, created_at) VALUES ('toy', 'toy', ?, '')",
                   (str(w.repo),))
    w.conn.execute("INSERT INTO approval (id, uid, project_id, gate, task_id, title, mode, configured_mode, status,"
                   " created_at) VALUES (?, ?, 'toy', 'merge', 't1', 'm', 'human', 'human', ?, '')", (gid, gid, status))
    w.conn.commit()


def test_a_rewrite_withdraws_the_gates_and_keeps_the_old_tip_until_dropped(w):
    old = w.commit("a.txt")
    w.take()
    gate(w, "approved", "ap1")
    gate(w, "open", "ap2")
    new = w.commit("a.txt", "x\n", "--amend", "--no-edit", "--date=2001-01-01T00:00:00")  # same content
    assert new != old and w.take() == new
    assert [approvals.get(w.conn, "toy", g)["status"] for g in ("ap1", "ap2")] == ["withdrawn", "withdrawn"]
    kept = "refs/moshpit/replaced/t1/" + old
    assert w.ref(kept) == old and w.ref("refs/heads/task/t1") == new
    detail = w.conn.execute("SELECT detail FROM audit_event WHERE action = 'task branch taken over'"
                            " ORDER BY id DESC").fetchone()[0]
    assert json.loads(detail)["rewritten"] is True
    with pytest.raises(GateError, match="needs an approved merge gate"):
        merge.merge_task(w.conn, None, {"id": "toy", "repo_path": str(w.repo)}, {"id": "t1", "status": "review"},
                         actor_type="human", actor_id="po")
    takeover.drop_replaced(w.repo, "t1")
    assert w.ref(kept) == ""


def test_a_rewritten_branch_stays_when_the_old_tip_cannot_be_kept(w):
    w.commit("a.txt")
    w.take()
    run_git(w.repo, "update-ref", "refs/moshpit/replaced/t1", "main")  # the folder of kept tips cannot be made
    w.commit("a.txt", "y\n", "--amend", "--no-edit")
    w.refused("import_failed")


def test_an_lfs_pointer_needs_its_file_in_the_project(w):
    oid = "ab" * 32
    head = w.commit("big.bin", f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 3\n")
    w.commit("notes.txt", f"an example:\nversion https://git-lfs.github.com/spec/v1\noid sha256:{'cd' * 32}\nsize 3\n")  # text that only quotes a pointer
    w.refused("lfs_missing")
    kept = w.repo / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4]
    kept.mkdir(parents=True)
    (kept / oid).write_bytes(b"big")
    assert w.take() != head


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
    assert not w.conn.in_transaction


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


class Bus:
    """Runs `act` once when the take-over publishes: between its two steps, with no lock held."""

    def __init__(self, act):
        self.act = act

    def publish(self, event: dict) -> None:
        act, self.act = self.act, None
        if act:
            act()


def rewritten(w: World) -> str:
    """An approved gate on a taken commit, then the branch rewritten in the folder. Returns the old tip."""
    old = w.commit("a.txt")
    w.take()
    gate(w, "approved", "ap1")
    w.commit("a.txt", "y\n", "--amend", "--no-edit")
    return old


def test_a_gate_raised_between_the_two_steps_is_withdrawn_too(w):
    rewritten(w)
    w.take(bus=Bus(lambda: gate(w, "open", "ap2")))
    assert [approvals.get(w.conn, "toy", g)["status"] for g in ("ap1", "ap2")] == ["withdrawn", "withdrawn"]


def test_a_branch_that_moved_between_the_two_steps_is_not_written_over(w):
    rewritten(w)
    with pytest.raises(takeover.TakeoverRefused):
        w.take(bus=Bus(lambda: run_git(w.repo, "update-ref", "refs/heads/task/t1", w.first)))
    assert w.ref("refs/heads/task/t1") == w.first


def test_a_symbolic_kept_ref_does_not_move_or_delete_what_it_names(w):
    old = rewritten(w)
    for name in (old, "planted"):
        run_git(w.repo, "symbolic-ref", f"refs/moshpit/replaced/t1/{name}", "refs/heads/main")
    w.take()
    assert w.ref("refs/heads/main") == w.first and w.ref(f"refs/moshpit/replaced/t1/{old}") == old
    takeover.drop_replaced(w.repo, "t1")
    assert w.ref("refs/heads/main") == w.first


_PTR = f"version https://git-lfs.github.com/spec/v1\noid sha256:{'ef' * 32}\nsize 3\n"


@pytest.mark.parametrize("versions", [
    ["a line above\n" + _PTR, _PTR],  # the last commit changes no `oid` line
    [_PTR.rstrip("\n")],
    [_PTR + "\n"],
    [_PTR.replace("\n", "\r\n")],
    [_PTR.replace("git-lfs.github", "hawser.github")],
    [" " + _PTR + " \t"],
], ids=["line_removed_later", "no_last_newline", "blank_line", "crlf", "old_version_line", "spaces_around"])
def test_every_form_that_lfs_reads_as_a_pointer_needs_its_file(w, versions):
    for text in versions:
        w.commit("big.bin", text)
    w.refused("lfs_missing")


def test_reading_the_new_files_takes_each_byte_once():
    class Counted(io.BytesIO):
        taken = 0

        def read(self, size: int | None = -1) -> bytes:
            data = super().read(size)
            self.taken += len(data)
            return data

        def readline(self, size: int | None = -1) -> bytes:
            data = super().readline(size)
            self.taken += len(data)
            return data

    blobs = [_PTR.encode(), b"plain\n" * 100, b""] * 100
    text = b"".join(b"%s blob %d\n%s\n" % (b"a" * 40, len(blob), blob) for blob in blobs)
    stream = Counted(text)
    assert list(takeover.lfs_pointers(stream, len(blobs))) == ["ef" * 32] * 100
    assert stream.taken == len(text)


def test_a_file_too_large_for_a_pointer_needs_no_lfs_file(w):
    head = w.commit("big.bin", _PTR + "\n" * 1000)
    assert w.take() == head


def test_the_lfs_check_has_limits_and_a_failing_git_is_not_a_pass(w):
    w.commit("a.txt")
    w.refused("import_failed", max_output=10)
    with pytest.raises(gitsafe.RunnerError):
        gitsafe.run_bounded(w.repo, "cat-file", "-p", "0" * 40, timeout=30, max_output=1000)


def test_more_files_do_not_mean_more_git_calls(tmp_path, w, monkeypatch):
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))

    def calls(files: int) -> int:
        for i in range(files):
            (w.folder / f"{files}-{i}").write_text(f"oid sha256:{files}-{i}\n")  # looks like a part of a pointer
        run_git(w.folder, "add", "-A")
        run_git(w.folder, "commit", "-q", "-m", "files")
        before = trace.read_text().count('"event":"start"')
        w.take()
        return trace.read_text().count('"event":"start"') - before

    w.commit("a.txt")
    w.take()
    assert calls(1) == calls(30) > 0


@pytest.mark.parametrize("name", ["refs/heads/task/t1", "refs/moshpit/incoming/t1"])
def test_a_symbolic_ref_in_the_project_does_not_move_or_delete_what_it_names(w, name):
    head = w.commit("a.txt")
    run_git(w.repo, "symbolic-ref", name, "refs/heads/main")
    assert w.take() == head
    assert w.ref("refs/heads/main") == w.first and w.ref("refs/heads/task/t1") == head


def test_a_tag_that_is_named_like_the_branch_is_not_the_branch(w):
    run_git(w.repo, "update-ref", "refs/tags/refs/heads/task/t1", w.first)
    assert w.take() == w.first == w.ref("refs/heads/task/t1")


def test_the_same_commit_again_changes_nothing(w):
    w.commit("a.txt")
    assert w.take() == w.take()
    assert w.conn.execute("SELECT count(*) FROM audit_event WHERE action = 'task branch taken over'").fetchone()[0] == 1


def test_a_commit_that_git_does_not_deliver_is_refused(w):
    head = w.commit("a.txt")
    (w.folder / ".git" / "shallow").write_text(head + "\n")  # the fetch ends well and leaves its ref unset
    w.refused("import_failed")


def test_a_history_that_git_cannot_walk_is_no_answer_about_shared_history(w):
    run_git(w.repo, "commit", "-q", "--allow-empty", "-m", "second")
    run_git(w.folder, "checkout", "-q", "--orphan", "other")
    w.commit("a.txt")
    run_git(w.folder, "branch", "-q", "-f", "task/t1", "other")
    (w.repo / ".git" / "objects" / w.first[:2] / w.first[2:]).unlink()
    w.refused("import_failed")


def test_an_incoming_folder_that_is_a_link_is_refused(tmp_path, w):
    w.commit("a.txt")
    (w.repo / ".git" / "refs" / "moshpit").mkdir()
    (w.repo / ".git" / "refs" / "moshpit" / "incoming").symlink_to(tmp_path)
    w.refused("import_failed")


@pytest.mark.parametrize("rewrite", [False, True])
def test_a_take_over_waits_for_one_before_it_and_takes_the_locks_as_a_merge_does(tmp_path, w, rewrite):
    head, was = w.commit("a.txt"), ""
    if rewrite:
        was = w.take()
        head = w.commit("a.txt", "y\n", "--amend", "--no-edit")

    def start(task_id: str) -> tuple[threading.Thread, threading.Event]:
        done = threading.Event()

        def take() -> None:
            project = {"id": "toy", "repo_path": str(w.repo), "main_branch": "main"}
            conn = db.connect(tmp_path / "db" / "m.db")  # a connection belongs to one thread
            with contextlib.suppress(takeover.TakeoverRefused):
                takeover.take_over(conn, None, project, task_id, w.folder, data_dir=w.data)
            conn.close()
            done.set()

        thread = threading.Thread(target=take)
        thread.start()
        return thread, done

    db.begin_write(w.conn)  # a merge takes the DB write lock first, then the repo lock
    first, first_done = start("t1")
    until(lambda: w.ref("refs/moshpit/incoming/t1") == head)
    second, second_done = start("t2")
    assert not second_done.wait(2)  # alone it would be refused at once: it has no branch
    assert REPO_LOCK.acquire(timeout=5)
    try:
        w.conn.commit()
        assert not first_done.wait(2) and w.ref("refs/heads/task/t1") == was
    finally:
        REPO_LOCK.release()
    first.join(60)
    second.join(60)
    assert w.ref("refs/heads/task/t1") == head
    rows = w.conn.execute("SELECT count(*) FROM audit_event WHERE action = 'task branch taken over'").fetchone()[0]
    assert rows == 1 + rewrite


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


@pytest.mark.parametrize("setting", ["config hook", "ignore in .gitmodules", "ignore in the config"])
def test_a_project_setting_that_git_switches_off_does_not_stop_a_take_over(tmp_path, w, setting):
    marker, head = tmp_path / "ran", w.commit("a.txt")
    ignore = '[submodule "lib"]\n\tignore = all\n'
    path, text = {"config hook": (".git/config", f"[hook \"x\"]\n\tcommand = touch '{marker}'\n"
                                                 "\tevent = reference-transaction\n"),
                  "ignore in .gitmodules": (".gitmodules", ignore),
                  "ignore in the config": (".git/config", ignore)}[setting]
    with (w.repo / path).open("a") as f:
        f.write(text)
    assert w.take() == head and w.ref("refs/heads/task/t1") == head
    assert not marker.exists()


def task(w: World, status: str) -> None:
    w.conn.execute("PRAGMA foreign_keys=OFF")
    w.conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
                   " VALUES ('toy', 't1', 't1', 'build', 't', ?, 'task/t1', 'po', '')", (status,))
    w.conn.commit()


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_the_branch_of_a_task_that_is_over_is_not_moved(w, status):
    w.commit("a.txt")
    head = w.take()
    w.commit("b.txt")
    task(w, status)

    w.take()

    assert w.ref("refs/heads/task/t1") == head


def test_a_task_cancelled_between_the_two_steps_keeps_its_branch_and_no_old_tip(w):
    old = rewritten(w)

    w.take(bus=Bus(lambda: task(w, "cancelled")))

    assert w.ref("refs/heads/task/t1") == old and w.ref(f"refs/moshpit/replaced/t1/{old}") == ""


def test_a_take_over_says_which_push_key_it_waits_for(w, monkeypatch):
    w.data.mkdir(exist_ok=True)
    (w.data / "integrations.yaml").write_text("other: {push: oops}\n")
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))

    with pytest.raises(takeover.TakeoverRefused) as e:
        w.take()

    assert e.value.category == "push_keys" and "other.push must be a mapping" in e.value.message
    assert str(w.data) not in e.value.message
