"""The operator's side of the command store for tests: accept what the repository offers, set or clear a command."""

import sqlite3

from moshpit import commands


def accept(conn: sqlite3.Connection, pid: str = "demo") -> None:
    """Adopt every waiting proposal, as the operator does on the review screen."""
    for p in commands.pending(conn, pid):
        commands.adopt(conn, pid, p["name"], p["sha256"], by="po")
    conn.commit()


def set_command(conn: sqlite3.Connection, name: str, line: str, pid: str = "demo") -> None:
    commands.set(conn, pid, name, commands.offer(line)[1], by="po")
    conn.commit()


def clear(conn: sqlite3.Connection, name: str, pid: str = "demo") -> None:
    """No command of this name: none accepted, and the repository offers none."""
    for table in ("project_command", "command_proposal", "repo_command"):
        conn.execute(f"DELETE FROM {table} WHERE project_id = ? AND name = ?", (pid, name))
    conn.commit()
