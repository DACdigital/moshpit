"""`moshpit mirror setup` and `confirm-main`: the mirror gets its main from the forge when nothing local would be lost,
else a person confirms the clone's sha. The forge is a local bare repo behind a stand-in ssh; the last test runs the
real commands in a terminal against a real sshd. The import runs in the real sandbox. FAKE values only."""

import getpass
import hashlib
import io
import json
import os
import pty
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

import pytest

from moshpit import audit, cli, db, gitsafe, mirror, mirror_remote, sandbox
from tests.conftest import init_repo, run_git
from tests.test_mirror_trust_host import SSHD, Sshd, Typed, _key, _keygen

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")

PID = "toy"
HOST = "forge.example"
REMOTE = f"git@{HOST}:org/toy.git"
BLOB, FPR = _key()
HOLDING = "refs/moshpit/holding/main"
SEEN = "refs/moshpit/compared/main"  # setup's own: what a person compares a waiting commit against
SERVER_SEEN = f"refs/moshpit/seen/{hashlib.sha256(REMOTE.encode()).hexdigest()[:16]}/main"  # this server's
MAIN = "refs/heads/main"


class Project:
    """A data dir, a project whose clone shares its first commit with the forge, and a pinned host key."""

    def __init__(self, tmp: Path, monkeypatch, remote: str | None = REMOTE, *, pin: bool = True):
        self.tmp = tmp
        self.clone = init_repo(tmp / "proj")
        self.forge = tmp / "forge.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.clone), str(self.forge)], check=True,
                       capture_output=True)
        self.data = tmp / "data"
        self.data.mkdir(mode=0o700)
        self.data.chmod(0o700)
        self.db = self.data / "moshpit.db"
        db.init_db(self.db)
        conn = db.connect(self.db)
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?,?,?,?,?)",
                     (PID, "u1", "Toy", str(self.clone), "2026-01-01T00:00:00Z"))
        conn.commit()
        conn.close()
        self.key = tmp / "FAKE-deploy-key"
        self.key.write_text("FAKE KEY, not a key\n")
        self.key.chmod(0o600)
        self.configure(remote)
        if pin:
            mirror_remote.trust_host(self.data, PID, f"{HOST} ssh-ed25519 {BLOB}", confirmed_fingerprint=FPR)
        self.ssh = tmp / "ssh"
        self.reachable(True)
        monkeypatch.setattr(gitsafe, "SSH", str(self.ssh))

    def configure(self, remote: str | None, key: str | None = "") -> None:
        push = {} if remote is None else {"remote": remote}
        if key is not None:
            push["key"] = key or str(self.key)
        (self.data / "integrations.yaml").write_text(json.dumps({PID: {"push": push}}))

    def reachable(self, yes: bool) -> None:
        serve = (f'case "$*" in *receive-pack*) exec /usr/bin/git-receive-pack \'{self.forge}\';; '
                 f"*) exec /usr/bin/git-upload-pack '{self.forge}';; esac")
        body = serve if yes else "echo 'FAKE ssh failure' >&2; exit 255"
        self.ssh.write_text(f"#!/bin/sh\n{body}\n")
        self.ssh.chmod(self.ssh.stat().st_mode | stat.S_IXUSR)

    def commit(self, repo: Path, name: str, message: str | None = None) -> str:
        (repo / name).write_text(f"{name}\n")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-q", "-m", message or name)
        return run_git(repo, "rev-parse", "HEAD")

    def forge_commit(self, name: str) -> str:
        work = self.tmp / f"work-{name}"
        subprocess.run(["git", "clone", "-q", str(self.forge), str(work)], check=True, capture_output=True)
        sha = self.commit(work, name)
        run_git(work, "push", "-q", "origin", "main")
        return sha

    def head(self, repo: Path | None = None) -> str:
        return run_git(repo or self.clone, "rev-parse", "HEAD")

    @property
    def mirror(self) -> Path:
        return self.data / "mirrors" / f"{PID}.git"

    def ref(self, name: str) -> str:
        return gitsafe.run_mirror(self.mirror, "rev-parse", "--verify", "--quiet", refs=[name]).stdout.strip()

    def audit(self) -> list[tuple[str, str, dict]]:
        conn = db.connect(self.db)
        try:
            return [(r["action"], r["actor_type"], json.loads(r["detail"])) for r in conn.execute(
                "SELECT action, actor_type, detail FROM audit_event ORDER BY id")]
        finally:
            conn.close()

    def setup(self, *, pid: str = PID) -> int:
        return cli.main(["mirror", "setup", pid, "--db", str(self.db)])


@pytest.fixture
def project(tmp_path, monkeypatch) -> Project:
    return Project(tmp_path, monkeypatch)


def created() -> tuple:
    return ("mirror create", "human", {"source": "new", "main": None})


def imported(sha: str) -> tuple:
    return ("mirror import", "human", {"outcome": "imported", "sha": sha})


def fetched(sha: str) -> tuple:
    return ("mirror fetch", "human", {"main": sha, "old": None})


def confirmed(sha: str, forge_sha: str | None) -> tuple:
    return ("mirror confirm", "human", {"sha": sha, "forge_sha": forge_sha})


def confirm(project: Project, monkeypatch, sha: str) -> int:
    monkeypatch.setattr(sys, "stdin", Typed(""))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    return cli.main(["mirror", "confirm-main", PID, sha, "--db", str(project.db)])


def errors_name_nothing(project: Project, err: str) -> None:
    assert str(project.tmp) not in err and HOST not in err and "FAKE" not in err


# ---------------------------------------------------------------- main from the forge


@pytest.mark.parametrize("forge_ahead", [False, True], ids=["equal", "behind"])
def test_a_clone_that_is_equal_or_behind_takes_the_forge_main(project, capsys, forge_ahead):
    mine = project.head()
    theirs = project.forge_commit("b.txt") if forge_ahead else mine
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert f"main is set to {theirs}" in out and "plan files and earlier approved tasks" in out
    assert project.ref(MAIN) == theirs and project.ref(HOLDING) == ""
    assert project.ref("refs/moshpit/forge/main") == ""
    assert project.audit() == [created(), imported(mine), fetched(theirs)]
    assert gitsafe.run_mirror(project.mirror, "fsck", "--strict").returncode == 0


def ready(project: Project, capsys) -> tuple[str, list]:
    """A set-up mirror: its main and the audit rows."""
    assert project.setup() == 0
    capsys.readouterr()
    return project.ref(MAIN), project.audit()


def test_setup_on_a_ready_mirror_fetches_the_server_main_and_leaves_its_own(project, capsys):
    main, rows = ready(project, capsys)
    tree = run_git(project.forge, "rev-parse", "main^{tree}")
    rewritten = run_git(project.forge, "commit-tree", tree, "-m", "rewritten")  # no parent: not a fast-forward
    run_git(project.forge, "update-ref", "refs/heads/main", rewritten)
    project.commit(project.clone, "later.txt")
    assert project.setup() == 0
    assert "already set up" in capsys.readouterr().out
    assert project.ref(MAIN) == main and project.ref(HOLDING) == "" and project.audit() == rows
    assert project.ref(SERVER_SEEN) == rewritten
    assert gitsafe.run_mirror(project.mirror, "cat-file", "-t", refs=[rewritten]).stdout.strip() == "commit"


@pytest.mark.parametrize("broken", ["unreachable", "host-key"])
def test_setup_on_a_ready_mirror_says_when_the_server_cannot_be_read(project, capsys, broken):
    main, rows = ready(project, capsys)
    seen = project.ref(SERVER_SEEN)
    if broken == "unreachable":
        project.reachable(False)
    else:
        mirror_remote.known_hosts_file(project.data, PID).unlink()
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "already set up" in err and "could not be fetched" in err and "nothing was set" not in err
    assert (f"moshpit mirror trust-host {PID}" in err) == (broken == "host-key")
    errors_name_nothing(project, err)
    assert project.ref(MAIN) == main and project.ref(SERVER_SEEN) == seen and project.audit() == rows


@pytest.mark.parametrize("set_up", [False, True], ids=["new", "ready"])
def test_a_server_main_that_cannot_be_noted_stops_setup(project, monkeypatch, capsys, set_up):
    project.commit(project.clone, "one.txt")
    if set_up:
        run_git(project.clone, "push", "-q", str(project.forge), "main")
        assert project.setup() == 0
    real = gitsafe.run_mirror

    def stuck(m, *args, **kw):
        if args[:2] == ("update-ref", SERVER_SEEN if set_up else SEEN):
            return subprocess.CompletedProcess(args, 1, "", "")
        return real(m, *args, **kw)

    monkeypatch.setattr(gitsafe, "run_mirror", stuck)
    capsys.readouterr()
    assert project.setup() == 1
    assert "git could not be run" in capsys.readouterr().err
    assert project.ref(HOLDING) == ""


def test_setup_on_a_ready_mirror_with_no_forge_fetches_nothing(project, monkeypatch, capsys):
    main, _ = ready(project, capsys)
    project.configure(None, key=None)
    project.reachable(False)
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "already set up" in out and "pushes task branches" not in out and project.ref(MAIN) == main


# ---------------------------------------------------------------- pending, and confirm


def test_local_commits_wait_for_a_person_who_sees_them(project, monkeypatch, capsys):
    project.commit(project.clone, "one.txt", "local one")
    sha = project.commit(project.clone, "two.txt", "local two")
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "2 commits" in out and "local one" in out and "local two" in out and "init" not in out
    assert f"moshpit mirror confirm-main {PID} {sha}" in out
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == sha
    assert confirm(project, monkeypatch, sha) == 0
    assert project.ref(MAIN) == sha and project.ref(HOLDING) == ""
    assert project.audit()[-1] == confirmed(sha, project.head(project.forge))
    rows = project.audit()
    assert confirm(project, monkeypatch, sha) == 0
    assert project.audit() == rows


def test_a_diverged_clone_shows_only_what_the_forge_lacks(project, capsys):
    project.forge_commit("theirs.txt")
    sha = project.commit(project.clone, "mine.txt", "only here")
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "1 commit" in out and "only here" in out and "theirs" not in out
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == sha


def test_setup_again_offers_the_clone_main_of_now_and_the_old_sha_is_refused(project, monkeypatch, capsys):
    base = project.head()
    old = project.commit(project.clone, "one.txt", "not wanted")
    assert project.setup() == 0
    run_git(project.clone, "reset", "-q", "--hard", base)
    new = project.commit(project.clone, "two.txt", "wanted")
    capsys.readouterr()
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert f"The commit that waits is {new}" in out and "wanted" in out and "not wanted" not in out
    assert project.ref(HOLDING) == new and project.ref(MAIN) == ""
    assert project.audit() == [created(), imported(old), imported(new)]
    assert confirm(project, monkeypatch, old) == 1
    assert project.ref(MAIN) == ""
    assert confirm(project, monkeypatch, new) == 0
    assert project.ref(MAIN) == new


def test_setup_again_with_the_same_clone_main_writes_no_second_row(project):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    assert project.setup() == 0
    assert project.ref(HOLDING) == sha and project.audit() == [created(), imported(sha)]


def test_after_a_confirm_a_reset_clone_changes_nothing(project, monkeypatch):
    base = project.head()
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    assert confirm(project, monkeypatch, sha) == 0
    rows = project.audit()
    run_git(project.clone, "reset", "-q", "--hard", base)
    project.commit(project.clone, "two.txt")
    assert project.setup() == 0
    assert project.ref(MAIN) == sha and project.ref(HOLDING) == "" and project.audit() == rows


def test_a_second_import_that_fails_leaves_nothing_to_confirm(project, monkeypatch, capsys):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    run_git(project.clone, "branch", "-m", "main", "other")
    capsys.readouterr()
    assert project.setup() == 1
    assert "no commit could be read on the main branch" in capsys.readouterr().err
    assert project.ref(HOLDING) == ""
    assert confirm(project, monkeypatch, sha) == 1
    assert "no commit waits" in capsys.readouterr().err
    assert project.ref(MAIN) == ""


def test_a_held_commit_that_cannot_be_dropped_stops_setup(project, monkeypatch, capsys):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    real = gitsafe.run_mirror

    def stuck(m, *args, **kw):
        if args == ("update-ref", "-d", HOLDING):
            return subprocess.CompletedProcess(args, 1, "", "")
        return real(m, *args, **kw)

    monkeypatch.setattr(gitsafe, "run_mirror", stuck)
    capsys.readouterr()
    assert project.setup() == 1
    assert "git could not be run" in capsys.readouterr().err
    assert project.ref(HOLDING) == sha


def test_a_commit_too_large_to_list_can_be_replaced(project, monkeypatch, capsys):
    base = project.head()
    (project.tmp / "msg").write_text("x" * (5 * 1024 * 1024))
    run_git(project.clone, "commit", "-q", "--allow-empty", "-F", str(project.tmp / "msg"))
    assert project.setup() == 1
    run_git(project.clone, "reset", "-q", "--hard", base)
    new = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    assert project.ref(HOLDING) == new


def test_setup_keeps_a_held_commit_that_main_does_not_contain(project):
    assert project.setup() == 0
    rows = project.audit()
    tree = run_git(project.clone, "rev-parse", "HEAD^{tree}")
    other = run_git(project.clone, "commit-tree", tree, "-m", "not in main")
    run_git(project.clone, "push", "-q", str(project.mirror), f"{other}:{HOLDING}")
    assert project.setup() == 0
    assert project.ref(HOLDING) == other and project.audit() == rows


# ---------------------------------------------------------------- the record of the forge's main


def test_the_confirm_row_holds_the_forge_main_the_person_compared_against(project, monkeypatch):
    theirs = project.forge_commit("theirs.txt")
    sha = project.commit(project.clone, "mine.txt")
    assert project.setup() == 0
    assert project.ref(SEEN) == theirs
    assert confirm(project, monkeypatch, sha) == 0
    assert project.audit()[-1] == confirmed(sha, theirs)


def test_a_forge_taken_out_of_the_config_leaves_no_forge_sha(project, monkeypatch):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    project.configure(None, key=None)
    assert project.setup() == 0
    assert project.ref(SEEN) == ""
    assert confirm(project, monkeypatch, sha) == 0
    assert project.audit()[-1] == confirmed(sha, None)


# ---------------------------------------------------------------- an audit row that cannot be written


def failing_audit(monkeypatch, action: str):
    """The write of one kind of row fails, as with a database another writer holds. Returns the undo."""
    real = audit.record

    def record(conn, pid, name, *args, **kw):
        if name == action:
            raise sqlite3.OperationalError("FAKE database is locked")
        return real(conn, pid, name, *args, **kw)

    monkeypatch.setattr(audit, "record", record)
    return lambda: monkeypatch.setattr(audit, "record", real)


def actions(project: Project) -> list[str]:
    return [a for a, _, _ in project.audit()]


@pytest.mark.parametrize("lost", ["mirror create", "mirror import", "mirror fetch"])
def test_a_setup_row_that_was_not_written_is_written_by_the_next_run(project, monkeypatch, capsys, lost):
    mine = project.head()
    theirs = project.forge_commit("b.txt")
    works = failing_audit(monkeypatch, lost)
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "audit log" in err and ("main is set" in err) == (lost == "mirror fetch")
    errors_name_nothing(project, err)
    works()
    assert project.setup() == 0
    assert project.ref(MAIN) == theirs and project.ref(HOLDING) == ""
    assert sorted(project.audit()) == sorted([created(), imported(mine), fetched(theirs)])


@pytest.mark.parametrize("again", ["confirm-main", "setup"])
def test_a_confirm_row_that_was_not_written_is_written_by_the_next_run(project, monkeypatch, capsys, again):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    works = failing_audit(monkeypatch, "mirror confirm")
    capsys.readouterr()
    assert confirm(project, monkeypatch, sha) == 1
    assert "main is set but the audit log could not be written" in capsys.readouterr().err
    assert project.ref(MAIN) == sha and "mirror confirm" not in actions(project)
    works()
    for _ in range(2):
        assert (confirm(project, monkeypatch, sha) if again == "confirm-main" else project.setup()) == 0
    assert project.audit()[-1] == confirmed(sha, project.head(project.forge))
    assert actions(project).count("mirror confirm") == 1 and project.ref(HOLDING) == ""


def test_a_refused_import_whose_row_cannot_be_written_is_not_called_a_set_main(project, monkeypatch, capsys):
    monkeypatch.setattr(gitsafe, "IMPORT_MAX_BYTES", 10)
    failing_audit(monkeypatch, "mirror import")
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "audit log" in err and "main is set" not in err
    assert project.ref(MAIN) == ""


@pytest.mark.parametrize("forge_has_it", [True, False], ids=["fetch", "confirm"])
def test_a_holding_ref_left_after_its_row_adds_no_second_row(project, monkeypatch, forge_has_it):
    if not forge_has_it:
        project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    if not forge_has_it:
        assert confirm(project, monkeypatch, project.head()) == 0
    main, rows = project.ref(MAIN), project.audit()
    run_git(project.clone, "push", "-q", str(project.mirror), f"{main}:{HOLDING}")  # a stop after the row
    assert project.setup() == 0
    assert project.audit() == rows and project.ref(HOLDING) == ""


def test_every_audit_row_is_written_with_the_mirror_unlocked(project, monkeypatch):
    """Spec 4.8: the database is never written under the mirror lock, which server code takes inside it."""
    real, rows = audit.record, []

    def record(conn, pid, action, *args, **kw):
        with mirror.opened(project.data, PID, "main") if project.mirror.exists() else nullcontext():
            rows.append(action)  # a lock this thread holds would have refused the open
        return real(conn, pid, action, *args, **kw)

    monkeypatch.setattr(audit, "record", record)
    assert project.setup() == 0  # main from the forge
    shutil.rmtree(project.mirror)
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    assert confirm(project, monkeypatch, sha) == 0
    assert rows == ["mirror create", "mirror import", "mirror fetch", "mirror create", "mirror import", "mirror confirm"]


@pytest.mark.parametrize("lost", ["mirror fetch", "mirror confirm"])
def test_a_rewritten_row_is_written_with_the_mirror_unlocked(project, monkeypatch, lost):
    if lost == "mirror confirm":
        project.commit(project.clone, "one.txt")
    works = failing_audit(monkeypatch, lost)
    project.setup()
    if lost == "mirror confirm":
        confirm(project, monkeypatch, project.head())
    works()
    real, rows = audit.record, []

    def record(conn, pid, action, *args, **kw):
        with mirror.opened(project.data, PID, "main"):
            rows.append(action)
        return real(conn, pid, action, *args, **kw)

    monkeypatch.setattr(audit, "record", record)
    assert project.setup() == 0
    assert rows == [lost]


# ---------------------------------------------------------------- the forge's side


def test_a_forge_commit_that_fails_the_object_check_sets_nothing(project, capsys):
    tree = run_git(project.forge, "rev-parse", "main^{tree}")
    parent = run_git(project.forge, "rev-parse", "main")
    bad = (f"tree {tree}\nparent {parent}\nauthor FAKE <f@example.invalid> 1 +0000\n"
           "committer FAKE no-mail 1 +0000\n\nbad\n")
    sha = subprocess.run(["git", "-C", str(project.forge), "hash-object", "-t", "commit", "-w", "--literally",
                          "--stdin"], input=bad, check=True, capture_output=True, text=True).stdout.strip()
    run_git(project.forge, "update-ref", "refs/heads/main", sha)
    assert project.setup() == 1
    assert "nothing was set" in capsys.readouterr().err
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == ""


def test_a_forge_ref_left_over_with_other_history_does_not_block_setup(project):
    mirror.create(project.data, PID, "main", repo_path=project.clone)
    blob = gitsafe.run_mirror(project.mirror, "hash-object", "--no-filters", "-w", "--stdin", input="")
    assert blob.returncode == 0
    other = init_repo(project.tmp / "other")
    project.commit(other, "unrelated.txt")
    run_git(other, "push", "-q", str(project.mirror), "HEAD:refs/moshpit/forge/main")
    assert project.setup() == 0
    assert project.ref(MAIN) == project.head()


def test_ctrl_c_during_setup_is_a_plain_line(project, monkeypatch, capsys):
    def stop(*args, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(mirror_remote, "fetch_main", stop)
    assert project.setup() == 1
    assert capsys.readouterr().err == "error: stopped; run the command again to check\n"


def test_without_a_forge_every_commit_waits_for_confirmation(tmp_path, monkeypatch, capsys):
    project = Project(tmp_path, monkeypatch, remote=None, pin=False)
    project.configure(None, key=None)
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "no push.remote" in out and "1 commit" in out and "init" in out
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == project.head()


def test_a_long_history_is_cut_and_counted(project, capsys):
    for i in range(52):
        run_git(project.clone, "commit", "-q", "--allow-empty", "-m", f"step {i:02d}")
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "52 commits" in out and "step 51" in out and "step 02" in out and "step 01" not in out
    assert "2 older commits are not listed" in out


def test_a_commit_subject_cannot_move_the_terminal_cursor(project, capsys):
    project.commit(project.clone, "x.txt", "safe\x1b[2K\rfaked\u202e end")
    assert project.setup() == 0
    out = capsys.readouterr().out
    assert "safe" in out and "\x1b" not in out and "\r" not in out and "\u202e" not in out


@pytest.mark.parametrize("given", ["f" * 40, "HEAD", "abc123"], ids=["other", "name", "short"])
def test_confirm_takes_only_the_sha_that_waits(project, monkeypatch, capsys, given):
    project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    rows = project.audit()
    capsys.readouterr()
    assert confirm(project, monkeypatch, given) != 0
    err = capsys.readouterr().err
    assert "sha" in err
    errors_name_nothing(project, err)
    assert project.ref(MAIN) == "" and project.audit() == rows


def test_confirm_never_replaces_a_set_main(project, monkeypatch, capsys):
    assert project.setup() == 0
    other = project.commit(project.clone, "one.txt")
    capsys.readouterr()
    assert confirm(project, monkeypatch, other) == 1
    assert "already has a main" in capsys.readouterr().err
    assert project.ref(MAIN) != other


@pytest.mark.parametrize("made", [False, True], ids=["no-mirror", "nothing-waiting"])
def test_confirm_with_nothing_waiting_says_to_run_setup(project, monkeypatch, capsys, made):
    if made:
        mirror.create(project.data, PID, "main", repo_path=None)
    assert confirm(project, monkeypatch, project.head()) == 1
    assert f"moshpit mirror setup {PID}" in capsys.readouterr().err
    assert project.audit() == []


def test_confirm_needs_a_terminal(project, monkeypatch, capsys):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["mirror", "confirm-main", PID, sha, "--db", str(project.db)]) == 1
    assert "needs a terminal" in capsys.readouterr().err
    assert project.ref(MAIN) == ""


# ---------------------------------------------------------------- locks a crash left in the mirror


def left_lock(project: Project, name: str) -> Path:
    """The mirror, with the lock file git leaves when it is killed while it writes `name`."""
    if not project.mirror.exists():
        mirror.create(project.data, PID, "main", repo_path=project.clone)
    lock = project.mirror / f"{name}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    return lock


@pytest.mark.parametrize("name", [HOLDING, "refs/moshpit/forge/main", SEEN, SERVER_SEEN, MAIN, "HEAD"])
def test_a_lock_a_crash_left_does_not_block_a_setup_that_takes_the_forge_main(project, name):
    lock = left_lock(project, name)
    assert project.setup() == 0
    assert project.ref(MAIN) == project.head() and project.ref(HOLDING) == "" and not lock.exists()


@pytest.mark.parametrize("name", [HOLDING, MAIN, "HEAD"])
def test_a_lock_a_crash_left_does_not_block_a_confirm(project, monkeypatch, name):
    sha = project.commit(project.clone, "one.txt")
    assert project.setup() == 0
    lock = left_lock(project, name)
    assert confirm(project, monkeypatch, sha) == 0
    assert project.ref(MAIN) == sha and project.ref(HOLDING) == "" and not lock.exists()


def server_main(project: Project) -> mirror_remote.ServerMain:
    return mirror_remote.server_main(project.data, PID, "main", remote=REMOTE, key=project.key)


def test_locks_left_on_the_server_records_do_not_stop_their_writes(project):
    assert project.setup() == 0
    main, task = project.ref(MAIN), "refs/heads/task/a"
    pushed = SERVER_SEEN.replace("/seen/", "/pushed/").removesuffix("main") + "task/a"
    seen_lock, pushed_lock = left_lock(project, SERVER_SEEN), left_lock(project, pushed)
    assert server_main(project) == (main, main)
    mirror_remote.set_pushed(project.data, PID, "main", remote=REMOTE, ref=task, sha=main)
    assert project.ref(pushed) == main and not seen_lock.exists() and not pushed_lock.exists()


# ---------------------------------------------------------------- the server's main, for the push


@pytest.mark.parametrize("again", [False, True], ids=["first-setup", "ready-mirror"])
def test_the_server_main_setup_saw_is_the_scan_base_after_the_server_moved_on(project, again):
    assert project.setup() == 0
    if again:
        project.forge_commit("b.txt")
        assert project.setup() == 0
    saw = project.head(project.forge)
    later = project.forge_commit("later.txt")
    assert server_main(project) == (later, saw)


def test_setup_while_a_push_of_the_project_runs_does_not_hurt_it(project, monkeypatch):
    """A push holds no mirror lock while it talks to the server, and a fetch only adds objects and writes its refs."""
    assert project.setup() == 0
    task, main = "refs/heads/task/a", project.ref(MAIN)
    assert gitsafe.run_mirror(project.mirror, "update-ref", task, main).returncode == 0
    project.forge_commit("theirs.txt")
    real, during = gitsafe.run_remote, []

    def run(m, *args, **kw):
        if args == ("push",):
            during.append(project.setup())  # the fetch, between the push's check and its network call
        return real(m, *args, **kw)

    monkeypatch.setattr(gitsafe, "run_remote", run)
    with mirror.push_lock(project.data, PID):
        mirror_remote.push_ref(project.data, PID, "main", remote=REMOTE, key=project.key, ref=task, sha=main)
    assert during == [0]
    assert run_git(project.forge, "rev-parse", task) == main
    assert gitsafe.run_mirror(project.mirror, "fsck", "--strict").returncode == 0


# ---------------------------------------------------------------- refusals: nothing is set


def test_an_unconfirmed_host_key_sets_nothing_and_names_the_command(tmp_path, monkeypatch, capsys):
    project = Project(tmp_path, monkeypatch, pin=False)
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert f"moshpit mirror trust-host {PID}" in err and "nothing was set" in err
    errors_name_nothing(project, err)
    assert not (project.data / "mirrors").exists() and project.audit() == []


def test_an_unreachable_forge_sets_nothing_and_a_second_run_works(project, monkeypatch, capsys):
    project.commit(project.clone, "one.txt")
    project.reachable(False)
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert f"moshpit mirror trust-host {PID}" in err and "nothing was set" in err
    errors_name_nothing(project, err)
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == ""
    assert confirm(project, monkeypatch, project.head()) == 1  # nothing to confirm without the forge's answer
    project.reachable(True)
    assert project.setup() == 0
    assert project.ref(HOLDING) == project.head()
    assert [a for a, _, _ in project.audit()] == ["mirror create", "mirror import"]


def test_a_forge_without_the_main_branch_sets_nothing(project, capsys):
    run_git(project.forge, "branch", "-m", "main", "other")
    assert project.setup() == 1
    assert "nothing was set" in capsys.readouterr().err
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == ""


def test_a_ready_mirror_with_no_usable_server_main_says_so(project, capsys):
    assert project.setup() == 0
    project.forge_commit("b.txt")
    (project.forge / "shallow").write_text(run_git(project.forge, "rev-parse", "main") + "\n")
    capsys.readouterr()
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "main branch could not be found on the server" in err and "task" not in err


def test_a_shallow_forge_sets_nothing(project, capsys):
    project.forge_commit("b.txt")
    (project.forge / "shallow").write_text(run_git(project.forge, "rev-parse", "main") + "\n")
    assert project.setup() == 1
    assert "nothing was set" in capsys.readouterr().err
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == ""


def test_a_main_that_cannot_be_written_is_an_error_with_no_row_for_it(project, capsys):
    project.commit(project.clone, "one.txt")
    project.reachable(False)
    assert project.setup() == 1
    base = project.head(project.forge)
    assert gitsafe.run_mirror(project.mirror, "hash-object", "--no-filters", "-w", "--stdin", input="x").returncode == 0
    (project.mirror / "refs" / "heads" / "main").mkdir()  # a folder where the ref file goes: it cannot be written
    (project.mirror / "refs" / "heads" / "main" / "x").write_text(base + "\n")
    project.reachable(True)
    run_git(project.clone, "push", "-q", str(project.forge), "main")
    capsys.readouterr()
    assert project.setup() == 1
    assert "git could not be run" in capsys.readouterr().err
    assert project.ref(MAIN) == ""
    assert [a for a, _, _ in project.audit()] == ["mirror create", "mirror import"]


@pytest.mark.parametrize("remote", ["forge-alias:org/toy.git", "https://forge.example/org/toy.git"],
                         ids=["alias", "https"])
def test_a_remote_that_names_no_real_host_is_refused(project, capsys, remote):
    project.configure(remote)
    assert project.setup() == 1
    assert "Host alias" in capsys.readouterr().err
    assert not (project.data / "mirrors").exists()


@pytest.mark.parametrize("key", [None, "/nowhere/FAKE-key", "~nobody-such-user/k"], ids=["none", "missing", "user"])
def test_a_missing_or_unusable_deploy_key_is_a_plain_note(project, capsys, key):
    project.configure(REMOTE, key=key)
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "key" in err and "/nowhere" not in err and "nobody-such" not in err
    assert not (project.data / "mirrors").exists()


def test_a_clone_with_no_main_is_a_plain_note(project, capsys):
    run_git(project.clone, "branch", "-m", "main", "other")
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "no commit could be read" in err
    errors_name_nothing(project, err)
    assert project.ref(MAIN) == ""


def test_an_unknown_project_or_a_broken_config_say_so(project, capsys, tmp_path):
    assert project.setup(pid="other") == 1
    assert "no such project" in capsys.readouterr().err
    (project.data / "integrations.yaml").write_text("{")
    assert project.setup() == 1
    assert "integrations.yaml cannot be read" in capsys.readouterr().err
    assert cli.main(["mirror", "setup", PID, "--db", str(tmp_path / "none.db")]) == 1
    assert "no moshpit database" in capsys.readouterr().err
    assert not (project.data / "mirrors").exists()


def test_a_database_that_cannot_be_read_is_a_plain_error(project, capsys):
    project.db.write_bytes(b"this is not a database, only FAKE bytes " * 30)
    assert project.setup() == 1
    assert capsys.readouterr().err == "error: the moshpit database cannot be read or written\n"


@pytest.mark.parametrize("args", [
    ["merge-base", "--is-ancestor", "a" * 40],
    ["rev-list", "a" * 40], ["rev-list", "--all", "--count", "a" * 40],
    ["update-ref", "-d", "refs/moshpit/holding/other"], ["update-ref", "-d", "refs/heads/main"]])
def test_the_new_mirror_rows_take_their_fixed_shape_only(args):
    gitsafe.guard_call("mirror", ["rev-list", "--count", "a" * 40])
    gitsafe.guard_call("mirror", ["update-ref", "-d", HOLDING])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", args)


FETCH = ["fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc",
         "--no-auto-maintenance"]
URL = "ssh://git@h.example/a.git"
SPEC = "refs/heads/main:refs/moshpit/forge/main"


@pytest.mark.parametrize("args,refs", [
    (FETCH[:-1], [URL, SPEC]), (FETCH + ["--upload-pack=/x"], [URL, SPEC]), (FETCH, [URL, f"+{SPEC}"]),
    (FETCH, [URL, "refs/heads/main:refs/heads/main"]), (FETCH, [URL]), (FETCH, [URL, SPEC, SPEC]),
    (FETCH, ["file:///a.git", SPEC])], ids=["flag-missing", "extra", "force", "into-main", "no-spec", "two", "file"])
def test_the_forge_fetch_is_one_branch_into_the_forge_ref_and_nothing_else(args, refs):
    gitsafe.guard_call("remote", FETCH, refs=[URL, SPEC])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("remote", args, refs=refs)


# ---------------------------------------------------------------- the scenario: a real sshd, a real terminal


def _in_terminal(*args: str) -> tuple[int, str]:
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", "import sys; from moshpit.cli import main; sys.exit(main())",
                             "mirror", *args], stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    if args[0] == "trust-host":
        os.write(master, f"{os.environ['FAKE_PUBLISHED']}\n".encode())
    out = b""
    while True:
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    os.close(master)
    return proc.wait(timeout=60), out.decode()


@pytest.mark.skipif(SSHD is None, reason="no sshd on this host")
def test_real_sshd_a_project_is_set_up_and_confirmed(tmp_path, monkeypatch):
    served = Path(tempfile.mkdtemp(prefix="moshpit-forge-", dir="/tmp"))  # no dot folder in the URL path
    user_key = tmp_path / "user-key"
    _keygen(user_key)
    server = Sshd(tmp_path, Path(f"{user_key}.pub"))
    try:
        monkeypatch.setenv("FAKE_PUBLISHED", server.start("host_key"))
        remote = f"ssh://{getpass.getuser()}@127.0.0.1:{server.port}{served}/forge.git"
        real_ssh = gitsafe.SSH
        (tmp_path / "p").mkdir()
        project = Project(tmp_path / "p", monkeypatch, remote, pin=False)
        monkeypatch.setattr(gitsafe, "SSH", real_ssh)
        project.configure(remote, key=str(user_key))
        shutil.copytree(project.forge, served / "forge.git")
        sha = project.commit(project.clone, "local.txt", "only on this machine")
        db_args = ("--db", str(project.db))

        code, out = _in_terminal("setup", PID, *db_args)
        assert code == 1 and f"moshpit mirror trust-host {PID}" in out, out
        code, out = _in_terminal("trust-host", PID, *db_args)
        assert code == 0 and "host key pinned" in out, out
        code, out = _in_terminal("setup", PID, *db_args)
        assert code == 0 and "only on this machine" in out and f"confirm-main {PID} {sha}" in out, out
        code, out = _in_terminal("confirm-main", PID, sha, *db_args)
        assert code == 0 and "main is set to" in out, out
        assert project.ref(MAIN) == sha and project.ref(HOLDING) == ""
        assert run_git(served / "forge.git", "rev-parse", "main") != sha  # nothing was pushed
    finally:
        server.stop()
        shutil.rmtree(served, ignore_errors=True)


def test_an_import_over_the_size_cap_is_stopped_recorded_and_leaves_nothing(project, monkeypatch, capsys):
    (project.clone / "big.bin").write_bytes(os.urandom(400_000))  # random: it does not compress
    run_git(project.clone, "add", ".")
    run_git(project.clone, "commit", "-q", "-m", "big")
    cap = gitsafe.IMPORT_MAX_BYTES
    monkeypatch.setattr(gitsafe, "IMPORT_MAX_BYTES", 100_000)
    assert project.setup() == 1
    err = capsys.readouterr().err
    assert "larger than the import limit" in err
    errors_name_nothing(project, err)
    assert project.ref(MAIN) == "" and project.ref(HOLDING) == "" and project.ref("refs/moshpit/incoming/main") == ""
    assert not list((project.mirror / "objects").rglob("tmp_*"))
    assert project.audit()[-1] == ("mirror import", "human", {"outcome": "refused", "category": "too_large"})
    monkeypatch.setattr(gitsafe, "IMPORT_MAX_BYTES", cap)
    assert project.setup() == 0
    assert project.ref(HOLDING) == project.head()


@pytest.mark.parametrize("command", ["log", "rev-list"])
def test_a_commit_list_that_cannot_be_made_is_an_error_not_a_short_list(project, monkeypatch, capsys, command):
    project.commit(project.clone, "one.txt")
    real = gitsafe.run_mirror

    def failing(m, *args, **kwargs):
        if args[0] == command:
            return subprocess.CompletedProcess(args, 128, "", "FAKE git failure")
        return real(m, *args, **kwargs)

    monkeypatch.setattr(gitsafe, "run_mirror", failing)
    assert project.setup() == 1
    got = capsys.readouterr()
    assert "git could not be run" in got.err and "confirm-main" not in got.out
    assert project.ref(MAIN) == ""
