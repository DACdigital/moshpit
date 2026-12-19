"""The autonomy flip moves main, the index entry and (when nobody edited it) the working-tree gates.yaml together,
under the repo lock, and only when main did not move meanwhile."""

import os
import shutil
import stat
import subprocess
import threading

import pytest

from moshpit.gates import autonomy
from moshpit.gates.autonomy import set_autonomy
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.conftest import run_git

GATES = ".moshpit/gates.yaml"


def _status(repo):
    return run_git(repo, "status", "--porcelain")


def _uncommitted(conn):
    return conn.execute("SELECT gates_uncommitted FROM project").fetchone()[0]


def _autonomy(conn):
    return conn.execute("SELECT autonomy FROM project").fetchone()[0]


def _ready(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    return repo


# the working-tree file follows the flip when it is still the committed text ------------------------

def test_a_flip_updates_a_clean_working_tree_file_and_status_stays_empty(conn, repo):
    _ready(conn, repo)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert "autonomy: autonomous" in (repo / GATES).read_text()
    assert _status(repo) == ""
    sync_project(conn, repo)
    assert _uncommitted(conn) == 0


def test_a_later_commit_a_does_not_undo_the_flip(conn, repo):
    _ready(conn, repo)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    run_git(repo, "commit", "-qam", "x", "--allow-empty")
    sync_project(conn, repo)
    assert _autonomy(conn) == "autonomous"


def test_the_switch_back_to_supervised_is_clean_and_a_commit_a_keeps_it(conn, repo):
    _ready(conn, repo)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert _status(repo) == ""
    sync_project(conn, repo)
    assert _uncommitted(conn) == 0
    set_autonomy(conn, None, "demo", "supervised", actor_id="human")
    assert "autonomy: supervised" in (repo / GATES).read_text()
    assert _status(repo) == ""
    sync_project(conn, repo)
    assert _uncommitted(conn) == 0
    run_git(repo, "commit", "-qam", "x", "--allow-empty")
    sync_project(conn, repo)
    assert _autonomy(conn) == "supervised"


def test_an_edited_working_tree_file_is_left_alone_and_still_reported_uncommitted(conn, repo):
    _ready(conn, repo)
    edited = (repo / GATES).read_text() + "# edited by an agent\n"
    (repo / GATES).write_text(edited)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert (repo / GATES).read_text() == edited
    sync_project(conn, repo)
    assert _uncommitted(conn) == 1


def test_a_symlink_at_the_path_is_not_followed_or_replaced(conn, repo, tmp_path):
    _ready(conn, repo)
    target = tmp_path / "target.yaml"
    (repo / GATES).unlink()
    # a link to a file with exactly the committed bytes: only the symlink check can stop the write
    target.write_bytes(subprocess.run(["git", "-C", str(repo), "show", f"main:{GATES}"], capture_output=True,
                                      check=True).stdout)
    before = target.read_bytes()
    os.symlink(target, repo / GATES)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert (repo / GATES).is_symlink()
    assert target.read_bytes() == before


def test_a_non_regular_file_at_the_path_is_left_alone(conn, repo):
    _ready(conn, repo)
    (repo / GATES).unlink()
    (repo / GATES).mkdir()
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert (repo / GATES).is_dir()


def test_the_working_tree_file_is_not_touched_when_head_is_another_branch(conn, repo):
    _ready(conn, repo)
    run_git(repo, "checkout", "-q", "-b", "side")
    before = (repo / GATES).read_text()
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert (repo / GATES).read_text() == before
    assert "autonomy: autonomous" in run_git(repo, "show", f"main:{GATES}")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_write_failure_leaves_the_file_old_and_the_next_sync_says_so(conn, repo):
    _ready(conn, repo)
    before = (repo / GATES).read_bytes()
    d = repo / ".moshpit"
    d.chmod(0o500)  # the temp file cannot be created: a real failure, nothing patched
    try:
        out = set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    finally:
        d.chmod(0o700)
    assert out["committed"]  # the ref moved: the flip itself stands
    assert "autonomy: autonomous" in run_git(repo, "show", f"main:{GATES}")
    assert (repo / GATES).read_bytes() == before  # old, never half-written
    assert not [p for p in d.iterdir() if p.name.startswith(".")]  # no temp file left behind
    sync_project(conn, repo)
    assert _uncommitted(conn) == 1  # honest: the file on disk differs from main


# real files in the places the flip must not write through ----------------------------------------------

class _Hung(BaseException):
    """Not an Exception and not an OSError: the code under test catches OSError and must not swallow a hang."""


def _flip_with_timeout(conn, seconds=5):
    """Run the flip in a daemon thread and wait a bounded time. No signals: SIGALRM would cancel pytest-timeout."""
    box: dict[str, object] = {}

    def run():
        try:
            box["out"] = set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread below
            box["exc"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise _Hung("the flip blocked")
    if "exc" in box:
        raise box["exc"]  # type: ignore[misc]
    return box["out"]


def _main_is_flipped(repo):
    assert "autonomy: autonomous" in run_git(repo, "show", f"main:{GATES}")


def _tree_listing(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_a_symlinked_moshpit_dir_is_not_written_through(conn, repo, tmp_path):
    _ready(conn, repo)
    outside = tmp_path / "outside"
    shutil.copytree(repo / ".moshpit", outside)  # holds a gates.yaml with exactly the committed bytes
    shutil.rmtree(repo / ".moshpit")
    os.symlink(outside, repo / ".moshpit")
    before, listing = (outside / "gates.yaml").read_bytes(), _tree_listing(outside)
    out = _flip_with_timeout(conn)
    assert out["committed"]
    _main_is_flipped(repo)
    assert (repo / ".moshpit").is_symlink()
    assert (outside / "gates.yaml").read_bytes() == before
    assert _tree_listing(outside) == listing


def test_a_fifo_at_the_path_is_left_alone_and_the_flip_does_not_hang(conn, repo):
    _ready(conn, repo)
    (repo / GATES).unlink()
    os.mkfifo(repo / GATES)
    out = _flip_with_timeout(conn)
    assert out["committed"]
    _main_is_flipped(repo)
    assert stat.S_ISFIFO(os.lstat(repo / GATES).st_mode)
    assert sorted(p.name for p in (repo / ".moshpit").iterdir() if p.name.startswith(".")) == []


def test_a_fifo_at_the_path_stays_a_fifo_when_the_committed_file_is_empty(conn, repo):
    # an empty FIFO read equals an empty committed blob: only the regular-file check stops the rename over it
    _ready(conn, repo)
    (repo / GATES).write_bytes(b"")
    run_git(repo, "add", GATES)
    run_git(repo, "commit", "-qm", "empty gates")
    assert subprocess.run(["git", "-C", str(repo), "show", f"main:{GATES}"], capture_output=True,
                          check=True).stdout == b""
    (repo / GATES).unlink()
    os.mkfifo(repo / GATES)
    out = _flip_with_timeout(conn)
    assert out["committed"]
    _main_is_flipped(repo)
    assert stat.S_ISFIFO(os.lstat(repo / GATES).st_mode)


def test_a_hard_linked_file_is_replaced_not_written_through(conn, repo, tmp_path):
    _ready(conn, repo)
    outside = tmp_path / "linked.yaml"
    os.link(repo / GATES, outside)  # same inode as the checkout file
    before = outside.read_bytes()
    out = _flip_with_timeout(conn)
    assert out["committed"]
    assert outside.read_bytes() == before
    assert "autonomy: autonomous" in (repo / GATES).read_text()
    assert _status(repo) == ""


def test_an_oversized_file_at_the_path_is_left_alone(conn, repo):
    _ready(conn, repo)
    big = b"autonomy: supervised\n" + b"# pad\n" * ((autonomy.MAX_GATES_BYTES // 6) + 1)
    assert len(big) > autonomy.MAX_GATES_BYTES
    (repo / GATES).write_bytes(big)
    out = _flip_with_timeout(conn)
    assert out["committed"]
    _main_is_flipped(repo)
    assert (repo / GATES).read_bytes() == big
    assert sorted(p.name for p in (repo / ".moshpit").iterdir() if p.name.startswith(".")) == []


# a gates.yaml that someone else staged keeps its staged blob ---------------------------------------

def test_a_gates_file_staged_by_someone_else_keeps_its_staged_blob(conn, repo):
    _ready(conn, repo)
    staged = (repo / GATES).read_text() + "# staged by someone\n"
    (repo / GATES).write_text(staged)
    run_git(repo, "add", GATES)
    want = run_git(repo, "hash-object", GATES)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert run_git(repo, "ls-files", "-s", GATES).split()[1] == want
    assert (repo / GATES).read_text() == staged


# main moved between the read and the ref update: the flip fails and the other commit stays --------

def _on_step(monkeypatch, step, action):
    real = autonomy._run

    def run(repo, *args, **kw):
        if args and args[0] == step:
            action(repo)
        return real(repo, *args, **kw)

    monkeypatch.setattr(autonomy, "_run", run)


def test_a_commit_landing_on_main_before_update_ref_makes_the_flip_fail_and_stays(conn, repo, monkeypatch):
    _ready(conn, repo)
    landed = []

    def land(r):
        main = run_git(r, "rev-parse", "refs/heads/main")
        tree = run_git(r, "rev-parse", "refs/heads/main^{tree}")
        other = run_git(r, "commit-tree", tree, "-p", main, "-m", "someone else")
        run_git(r, "update-ref", "refs/heads/main", other, main)
        landed.append(other)

    _on_step(monkeypatch, "update-ref", land)
    out = set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert landed and out["committed"] is False
    assert run_git(repo, "rev-parse", "refs/heads/main") == landed[0]


# the flip holds the repo lock while it works --------------------------------------------------------

def test_the_flip_holds_the_repo_lock_during_its_git_steps(conn, repo, monkeypatch):
    _ready(conn, repo)
    seen = {}

    def probe(r):
        got = []
        t = threading.Thread(target=lambda: got.append(autonomy.REPO_LOCK.acquire(timeout=0.3)))
        t.start()
        t.join()
        if got and got[0]:
            autonomy.REPO_LOCK.release()
        seen[len(seen)] = got[0]

    for step in ("hash-object", "update-ref"):
        _on_step(monkeypatch, step, probe)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert seen == {0: False, 1: False}  # another thread could not take the lock at either step


# the working-tree edit is the only thing a flip may write to the checkout --------------------------

def test_committed_text_after_the_flip_has_only_the_autonomy_line_changed(conn, repo):
    from moshpit.sync import committed_gates
    _ready(conn, repo)
    old = committed_gates(repo, "main")
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    new = committed_gates(repo, "main")
    assert old.replace("autonomy: supervised", "autonomy: autonomous", 1) == new
