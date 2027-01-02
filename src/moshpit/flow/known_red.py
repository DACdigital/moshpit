"""Red tests a project had on main before moshpit came, which a person accepted: a check passes with them and only
with them. The list comes from the stored first run (flow/first_tests.py) and only gets shorter.

A run is let through only when it shows that it named every test that failed: the same command, the runner's exit
code for failed tests, one summary whose count is the number of names, and no sign that a part of the tests did not
run. Anything else fails as without a list."""

import json
import re
import shlex
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from moshpit import audit, db
from moshpit.flow import checks
from moshpit.flow.first_tests import _ANSI, _RUNNERS, red_names
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths

FAILED_EXIT = 1  # pytest, unittest, jest and vitest end with it when tests failed and the run was complete
# A part of the tests did not run, or something other than a test failed.
_NOT_WHOLE = re.compile(r"^!+ .* !+$|Test suite failed to run|unittest\.loader\._FailedTest|^ERROR: (?:setUp|tearDown)"
                        r"(?:Class|Module) |coverage threshold|Required test coverage|does not meet .*threshold|"
                        r"^ *Errors +\d+ errors?$|^Test Suites: .* of \d+ total", re.M)
# The letter of the runner's stop-early flag, which it also takes in a bundle (-vf), and its long spelling. A pytest
# that stopped says so itself.
_STOP_LETTER = {"unittest": "f", "jest": "b"}
# runner: its one line of counts
_COUNTS = {"pytest": r"^(?:=+ )?(\d+ [a-z].*?) in [\d.]+s(?: \([\d:]+\))?(?: =+)?$", "unittest": r"^FAILED \((.*)\)$",
           "jest": r"^Tests: +(.*\d+ total)$", "vitest": r"^ *Tests +(.*\(\d+\))$"}
_FAILED = {"pytest": r"(\d+) (?:failed|errors?)\b", "unittest": r"(?:failures|errors|unexpected successes)=(\d+)",
           "jest": r"(\d+) failed", "vitest": r"(\d+) failed"}


def _closes_more(text: str) -> bool:
    depth = 0
    for char in text:
        depth += (char == "[") - (char == "]")
        if depth < 0:
            return True
    return False


def _named(runner: str, text: str) -> int | None:
    """How many red tests the output names, or None when a name may stand for more than one test."""
    if runner == "pytest":
        lines = re.split(_RUNNERS[runner][0], text, flags=re.M)[-1]
        rows = re.findall(r"^(FAILED|ERROR) (.+?)(?: - (.*))?$", lines, re.M)
        found = {(kind, n) for kind, n, _ in rows}
        # no "::": a whole file did not load. Brackets that do not pair, "] - [", or a "]" in the message that nothing
        # there opens: the id was cut at " - ".
        if (re.search(r"^(?:FAILED|ERROR) .*\] - \[", lines, re.M)
                or any("::" not in n or n.count("[") != n.count("]") for _, n in found)
                or any(n.endswith("]") and _closes_more(message) for _, n, message in rows)):
            return None
        return len(found)
    if runner == "unittest":
        return len(set(re.findall(r"^(FAIL|ERROR): (\S+ \([^)\s]+\))", text, re.M)))
    names = red_names(text)
    if names is None or (runner == "vitest" and any(" [ " in n for n in names[1])):  # "[ file ]": the file did not load
        return None
    return len(names[1])


def _stops_early(runner: str, cmd: list[str]) -> bool:
    """Whether the command may tell the runner to stop at the first red test. Each word counts, also inside a shell
    argument; a word wrongly taken for the flag only means no test is left out."""
    for word in re.sub(r"['\"]", "", " ".join(cmd)).split():  # a shell takes the quotes off
        name = word.split("=")[0]
        letter = _STOP_LETTER.get(runner)
        if letter and word.startswith("-") and not word.startswith("--") and letter in word:
            return True
        if runner == "unittest" and len(name) > 2 and "--failfast".startswith(name):  # argparse takes a prefix
            return True
        if runner == "jest" and name == "--b" or runner in ("jest", "vitest") and name.startswith("--bail"):
            return True
    return False


def _all_files_ran(text: str) -> bool:
    """vitest counts its files: fewer results than files means a run that stopped."""
    lines = re.findall(r"^ *Test Files +(.*)\((\d+)\)$", text, re.M)
    return len(lines) == 1 and sum(map(int, re.findall(r"\d+", lines[0][0]))) == int(lines[0][1])


def left_out(accepted: list[str], cmd: list[str], returncode: int | None, output: str, cwd: Path | str) -> list[str] | None:
    """The red tests of this run when every one of them is on `accepted`, so the run passes without them; else None.
    `cwd`: the checkout it ran in, taken out of the names as the first run takes its own out."""
    text = _ANSI.sub("", output)
    parsed = red_names(text)
    if returncode != FAILED_EXIT or parsed is None or _NOT_WHOLE.search(text):
        return None
    runner, names = parsed
    if _stops_early(runner, cmd):
        return None
    counts = re.findall(_COUNTS[runner], text, re.M)
    if len(counts) != 1 or sum(map(int, re.findall(_FAILED[runner], counts[0]))) != _named(runner, text):
        return None
    if runner == "vitest" and not _all_files_ran(text):
        return None
    names = sorted({scrub_paths(n.replace(str(cwd), ".")) for n in names})
    return names if set(names) <= set(accepted) else None


def _texts(conn: sqlite3.Connection, pid: str, cmd: list[str]) -> tuple[str, str | None]:
    setup = checks.runnable(conn, pid, "setup")
    return shlex.join(cmd), shlex.join(setup) if setup else None


Excuse = Callable[[int | None, str, Path | str], list[str] | None]


def excuser(conn: sqlite3.Connection, pid: str, cmd: list[str]) -> Excuse | None:
    """For a check about to run the project's test command `cmd`: (returncode, output, checkout) -> the red tests it
    may leave out, or None. None itself when no list is accepted for this command and setup command."""
    row = conn.execute("SELECT * FROM red_accept WHERE project_id = ?", (pid,)).fetchone()
    if not row or (row["command"], row["setup"]) != _texts(conn, pid, cmd):
        return None
    accepted = json.loads(row["names"])
    return lambda returncode, output, cwd: left_out(accepted, cmd, returncode, output, cwd)


def note(conn: sqlite3.Connection, pid: str, what: str, target: tuple[str, str], names: list[str]) -> None:
    """The audit row a person reads where a check passed with red tests left out."""
    said = "1 red test" if len(names) == 1 else f"{len(names)} red tests"
    audit.record(conn, pid, f"{what} passed, {said} accepted before left out", *target, {"left_out": names},
                 actor_type="moshpit", actor_id="moshpit")


def seen(conn: sqlite3.Connection, pid: str, ref: str, names: list[str] | None) -> None:
    """Keep what one check saw: for a test result the names it left out, for a merge check ("merge:<task>") the red
    tests of the tree the merge makes. None forgets it."""
    if names is None:
        conn.execute("DELETE FROM red_seen WHERE project_id = ? AND ref = ?", (pid, ref))
    else:
        conn.execute("INSERT OR REPLACE INTO red_seen (project_id, ref, names) VALUES (?,?,?)",
                     (pid, ref, json.dumps(names)))


def of_results(conn: sqlite3.Connection, pid: str) -> dict[str, list[str]]:
    return {r["ref"]: json.loads(r["names"])
            for r in conn.execute("SELECT ref, names FROM red_seen WHERE project_id = ?", (pid,))}


def merged(conn: sqlite3.Connection, pid: str, tid: str) -> None:
    """The task is on main: a test that was green on its merge check leaves the list. No commit."""
    row = conn.execute("SELECT names FROM red_seen WHERE project_id = ? AND ref = ?", (pid, f"merge:{tid}")).fetchone()
    held = conn.execute("SELECT names FROM red_accept WHERE project_id = ?", (pid,)).fetchone()
    if not row or not held:
        return
    before, red = json.loads(held["names"]), set(json.loads(row["names"]))
    after = [n for n in before if n in red]
    if after != before:
        conn.execute("UPDATE red_accept SET names = ? WHERE project_id = ?", (json.dumps(after), pid))
        audit.record(conn, pid, "shortened the accepted red tests", "task", tid,
                     {"now_green": [n for n in before if n not in red]}, actor_type="moshpit", actor_id="moshpit")
    seen(conn, pid, f"merge:{tid}", None)


def view(conn: sqlite3.Connection, pid: str) -> dict[str, Any]:
    """`offered`: what a person can accept now, from the stored first run. `accepted`: the list in force, or None."""
    run = conn.execute("SELECT * FROM first_test_run WHERE project_id = ?", (pid,)).fetchone()
    held = conn.execute("SELECT * FROM red_accept WHERE project_id = ?", (pid,)).fetchone()
    ever = None if held is None else json.loads(held["names"])  # whatever command it was for: nothing comes back
    try:
        current = _texts(conn, pid, checks.runnable(conn, pid, "test") or [])
    except GateError:
        current = None
    accepted = ever if held and (held["command"], held["setup"]) == current else None
    offered: list[str] = []
    if run and run["outcome"] == "red" and run["red_tests"] is not None and current == (run["command"], run["setup"]):
        offered = [n for n in json.loads(run["red_tests"]) if ever is None or n in ever]
        if accepted is not None and set(offered) == set(accepted):
            offered = []  # nothing would change
    return {"offered": offered, "accepted": accepted}


def accept(conn: sqlite3.Connection, pid: str, names: list[str], by: str) -> None:
    """A person accepts `names` of what is offered. A list once accepted never gets a name back. Commits."""
    db.begin_write(conn)
    offered = view(conn, pid)["offered"]
    if not names or not set(names) <= set(offered):
        conn.rollback()
        raise GateError(409, "RED_LIST_CHANGED", "these are not the red tests moshpit offers now; reload and read the "
                        "list again")
    run = conn.execute("SELECT command, setup FROM first_test_run WHERE project_id = ?", (pid,)).fetchone()
    kept = sorted(set(names))
    conn.execute("INSERT OR REPLACE INTO red_accept (project_id, command, setup, names, accepted_by, accepted_at) "
                 "VALUES (?,?,?,?,?,?)", (pid, run["command"], run["setup"], json.dumps(kept), by, db.now()))
    audit.record(conn, pid, "accepted red tests", "project", pid, {"names": kept}, actor_type="human", actor_id=by)
    conn.commit()
