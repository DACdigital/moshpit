"""Helpers to make one step of a decision fail for real, and to check what a failure leaves behind.

A git failure is a real `pre-commit` hook that refuses the commit and prints the repo path on stderr, as git does.
A database failure is a SQL trigger that aborts the statement, or a deferred foreign key that fails at COMMIT.
"""

import sqlite3
from pathlib import Path

FAILURE_ACTION = "decision step failed"


def refuse_commit_of(repo: Path, *rels: str) -> None:
    """Install a pre-commit hook that refuses any commit whose staged files include one of `rels`."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nfor p in " + " ".join(f"'{r}'" for r in rels) + "; do\n"
                    "  if git diff --cached --name-only | grep -Fxq -- \"$p\"; then\n"
                    "    echo \"pre-commit: refusing $p in $(pwd)\" >&2\n"
                    "    exit 1\n"
                    "  fi\n"
                    "done\n")
    hook.chmod(0o755)


def refuse_commit_and_break_branch(repo: Path, branch: str, *rels: str) -> None:
    """Like refuse_commit_of, and the hook also leaves the branch ref as garbage: the commit fails and git can no
    longer say what HEAD holds."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nfor p in " + " ".join(f"'{r}'" for r in rels) + "; do\n"
                    "  if git diff --cached --name-only | grep -Fxq -- \"$p\"; then\n"
                    f"    echo garbage > .git/refs/heads/{branch}\n"
                    "    exit 1\n"
                    "  fi\n"
                    "done\n")
    hook.chmod(0o755)


def db_fails(f, sql: str) -> None:
    """Run setup SQL (a trigger or a table) on the server's database file."""
    c = sqlite3.connect(f.c.app.state.db_path, isolation_level=None)
    try:
        c.executescript(sql)
    finally:
        c.close()


def counter_update_fails(f) -> None:
    db_fails(f, "CREATE TRIGGER zz_counter BEFORE UPDATE ON counter WHEN NEW.name = 'decision'"
                " BEGIN SELECT RAISE(ABORT, 'counter is locked'); END;")


def counter_insert_fails(f) -> None:
    db_fails(f, "CREATE TRIGGER zz_counter_new BEFORE INSERT ON counter WHEN NEW.name = 'decision'"
                " BEGIN SELECT RAISE(ABORT, 'counter is locked'); END;")


def audit_of_decision_fails(f) -> None:
    db_fails(f, "CREATE TRIGGER zz_audit BEFORE INSERT ON audit_event WHEN NEW.action = 'recorded decision'"
                " BEGIN SELECT RAISE(ABORT, 'audit is full'); END;")


def db_commit_fails(f) -> None:
    """The audit row of a recorded decision adds a child row whose parent is missing; the foreign key is deferred, so
    the INSERT works and the COMMIT is what fails."""
    db_fails(f, "CREATE TABLE zz_parent (id TEXT PRIMARY KEY);"
                "CREATE TABLE zz_child (pid TEXT REFERENCES zz_parent(id) DEFERRABLE INITIALLY DEFERRED);"
                "CREATE TRIGGER zz_commit AFTER INSERT ON audit_event WHEN NEW.action = 'recorded decision'"
                " BEGIN INSERT INTO zz_child VALUES ('missing'); END;")


def no_lock_left(f) -> None:
    """A second connection can take the write lock: no transaction is open. Short wait: only a leaked transaction
    makes it fail."""
    c = sqlite3.connect(f.c.app.state.db_path, timeout=2, isolation_level=None)
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("ROLLBACK")
    finally:
        c.close()


def failure_rows(f) -> list[dict]:
    return f.sql("SELECT object_type, object_id, detail FROM audit_event WHERE action = ?", FAILURE_ACTION)


def recorded_rows(f) -> list[dict]:
    return f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision'")


def committed(f, rel: str) -> bytes | None:
    """The bytes of `rel` in HEAD, or None when HEAD has no such file."""
    import subprocess
    r = subprocess.run(["git", "-C", str(f.repo), "show", f"HEAD:{rel}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def check_left_clean(f, done, *, step: str) -> None:
    """What every failed step must leave: git status clean, no open transaction, a reply without the repo path or
    git's stderr, and exactly one audit row for the failure."""
    assert f.git("status", "--porcelain").strip() == ""
    no_lock_left(f)
    text = str(done)
    assert str(f.repo) not in text and "index.lock" not in text and "pre-commit" not in text and "refusing" not in text
    rows = failure_rows(f)
    assert len(rows) == 1 and step in rows[0]["detail"], rows
    assert str(f.repo) not in rows[0]["detail"]
