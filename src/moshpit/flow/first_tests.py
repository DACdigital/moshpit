"""The test run of an attached project on main, before its first task.

Only the commands in the command store run (`checks.runnable`): a text of the project is there only after a person's
yes for exactly that text. They run where the checks of a task run them, in the sandbox, in a fresh checkout of one
commit of main. A run that hit a limit, had no sandbox or had no working setup is "not_run", never green. The names of
the red tests are read from the output of pytest, unittest, jest and vitest; any other run is only red or green."""

import contextlib
import json
import re
import secrets
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from moshpit import audit, db, gitsafe, sandbox
from moshpit.flow import checks
from moshpit.flow.discovery import publish
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths
from moshpit.safe_read import ReadError, make_dirs_under
from moshpit.worktree import SetupFailed, WorktreeError, WorktreeManager

MAX_NAMES, MAX_NAME = 5000, 500  # a longer list or name is not stored: the run is then only red
NO_FOLDER = "the worktree folder of the project is not a plain folder"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# runner: a line that only its summary has, and the line of one red test
_RUNNERS = {"pytest": (r"^=+ short test summary info =+$", r"^(?:FAILED|ERROR) (.+?)(?: - .*)?$"),
            "unittest": (r"^Ran \d+ tests? in ", r"^(?:FAIL|ERROR): (\S+) \(([^)\s]+)\)"),
            "jest": (r"^Test Suites: ", r"^(?:FAIL +(\S+)(?: \([\d.]+ m?s\))?| +\u25cf (.+))$"),  # a slow file has its time
            "vitest": (r"^ *Test Files +\d", r"^ *FAIL +(.+)$")}


def red_names(output: str) -> tuple[str, list[str]] | None:
    """(runner, names of the red tests) when the output is of exactly one known runner and names red tests, else None."""
    text = _ANSI.sub("", output)
    found = [runner for runner, (summary, _) in _RUNNERS.items() if re.search(summary, text, re.M)]
    if len(found) != 1:
        return None
    runner = found[0]
    if runner == "pytest":  # a test may print such a line: only the summary counts
        text = re.split(_RUNNERS[runner][0], text, flags=re.M)[-1]
    names, file = set(), ""
    for m in re.finditer(_RUNNERS[runner][1], text, re.M):
        if runner == "unittest":  # an older Python names only the class in the brackets
            names.add(m[2] if m[2].endswith(f".{m[1]}") else f"{m[2]}.{m[1]}")
        elif runner == "jest" and m[1]:
            file = m[1]
        else:
            names.add(f"{file}: {m[2]}" if runner == "jest" else m[1].strip())
    if not names or len(names) > MAX_NAMES or any(len(n) > MAX_NAME or not n.isprintable() for n in names):
        return None
    return runner, sorted(names)


def view(conn: sqlite3.Connection, pid: str) -> dict | None:
    """The stored run for the page, or None when none ran. `red` is None when the names could not be read."""
    row = conn.execute("SELECT * FROM first_test_run WHERE project_id = ?", (pid,)).fetchone()
    if not row:
        return None
    return {**{k: row[k] for k in ("command", "setup", "outcome", "reason", "runner", "log_tail", "ran_at")},
            "commit": row["commit_sha"], "red": None if row["red_tests"] is None else json.loads(row["red_tests"])}


def _work_started(conn: sqlite3.Connection, pid: str) -> bool:
    """A task of the project was built once, whatever became of it: its audit row stays."""
    return conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = 'changed task status' AND"
                        " json_extract(detail, '$.to') = 'building'", (pid,)).fetchone() is not None


def _result(project: dict, commit: str, setup: list[str] | None, test: list[str], data_dir: Path, timeout: float) -> dict:
    """Run both commands in a checkout of `commit` that is removed afterwards."""
    repo = project["repo_path"]
    folders = WorktreeManager(repo, project["worktree_dir"])
    try:  # as for a task folder: no link on the way, and the folder is kept out of the person's `git status`
        if folders.dir_error:
            raise WorktreeError(folders.dir_error)
        folders._exclude_root()
        make_dirs_under(folders.repo, folders.root.relative_to(folders.repo).parts)
    except (WorktreeError, ReadError):
        return {"outcome": "not_run", "reason": NO_FOLDER}
    scratch = folders.root / f"_first-{secrets.token_hex(4)}"

    def shown(text: str) -> str:
        return scrub_paths(text.replace(str(scratch), "."))
    with checks._repo_lock(repo):
        added = gitsafe.run(repo, "worktree", "add", "--detach", str(scratch), commit)
    if added.returncode != 0:
        return {"outcome": "not_run", "reason": "git could not make a checkout of main"}
    try:
        try:
            checks.run_setup(project, scratch, setup)
        except SetupFailed as e:
            return {"outcome": "not_run", "reason": e.said, "log_tail": shown(e.output)}
        r = sandbox.run_project_command(test, kind="test", cwd=scratch, timeout=timeout, data_dir=data_dir, repo=repo)
        if r.limit:
            return {"outcome": "not_run", "reason": r.reason, "log_tail": shown(r.output)}
        if r.returncode == 0:
            return {"outcome": "green", "red": [], "log_tail": shown(r.output)}
        runner, red = red_names(r.output) or (None, None)
        return {"outcome": "red", "runner": runner, "red": red and sorted({shown(n) for n in red}),
                "log_tail": shown(r.output)}
    finally:
        with checks._repo_lock(repo):
            gitsafe.run(repo, "worktree", "remove", "--force", str(scratch))
        checks._remove_scratch(repo, scratch)


def run(db_path: Path | str, bus: Any, data_dir: Path | str, pid: str, *, timeout: float = checks.TIMEOUT_S) -> dict | None:
    """Run the accepted setup and test commands of an attached project on its main and store what came back; a new
    run replaces the stored one. None, and nothing runs, when the project was not attached, has no test command,
    one of the two commands waits for a person or a task has started: the stored run is what main did before
    moshpit's work. Blocking: call it from a thread."""
    with contextlib.closing(db.connect(db_path)) as conn:
        project = conn.execute("SELECT p.* FROM project p JOIN attach a ON a.id = p.id WHERE p.id = ?", (pid,)).fetchone()
        if not project or _work_started(conn, pid):
            return None
        try:
            test, setup = checks.runnable(conn, pid, "test"), checks.runnable(conn, pid, "setup")
            commit = gitsafe.branch_sha(project["repo_path"], project["main_branch"])
        except GateError:
            return None
        if not test:
            return None
        conn.rollback()  # no read is held open while the commands run
        got = {"reason": None, "runner": None, "red": None, "log_tail": "",
               **_result(dict(project), commit, setup, test, Path(data_dir), timeout)}
        db.begin_write(conn)
        try:  # a yes taken back or given for another text while the commands ran: this result is nobody's
            still = (checks.runnable(conn, pid, "test"), checks.runnable(conn, pid, "setup")) == (test, setup)
        except GateError:
            still = False
        if not still or _work_started(conn, pid):  # a task that started while the commands ran ends it too
            conn.rollback()
            return None
        conn.execute("INSERT OR REPLACE INTO first_test_run (project_id, commit_sha, command, setup, outcome, reason,"
                     " runner, red_tests, log_tail, ran_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (pid, commit, shlex.join(test), setup and shlex.join(setup), got["outcome"], got["reason"],
                      got["runner"], None if got["red"] is None else json.dumps(got["red"]),
                      got["log_tail"][-checks.LOG_TAIL:], db.now()))
        audit.record(conn, pid, "ran first tests", "project", pid, {"outcome": got["outcome"], "commit": commit},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        publish(bus, pid, "first_tests", outcome=got["outcome"])
        return view(conn, pid)
