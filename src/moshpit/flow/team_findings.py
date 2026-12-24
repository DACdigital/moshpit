"""Team findings: short facts a builder leaves on moshpit_done, kept in the database for later builders.

The text is written by an agent: it is data, cleaned here and never an instruction. Off unless integrations.yaml
says `team_findings: {enabled: true}` for the project. Nothing here may block the run that reports done.
"""

import json
import sqlite3
import time
import unicodedata
from pathlib import Path

from moshpit import db
from moshpit.flow.gitio import branch_sha, git
from moshpit.flow.paths import normalise_owns, normalise_stored
from moshpit.flow.plan import NOT_BUILDERS, overlaps
from moshpit.gates.errors import GateError
from moshpit.integrations import config
from moshpit.privacy import safe_text

MAX_PER_TASK = 3
MAX_FILES = 5
MAX_TEXT = {"fact": 300, "checked": 150}
MAX_CHECKED = 20  # matches checked for staleness per read
CHANGED_SHARE = 0.3  # of the lines a file had at the merge
READ_BUDGET_S = 5.0  # for all the git calls of one read


def enabled(data_dir: Path | str, project_id: str, role_id: str | None) -> bool:
    """True when this role builds and the project switched team findings on."""
    if role_id in NOT_BUILDERS:
        return False
    try:
        return (config.section(data_dir, project_id, "team_findings") or {}).get("enabled") is True
    except Exception:  # a bad file can raise more than ConfigError; a start or a report must not fail on it
        return False


def _clean(text: str) -> str:
    """One line without control or format characters. They go first: one inside a key would hide it."""
    kept = "".join(ch for ch in " ".join(text.split()) if not unicodedata.category(ch).startswith("C"))
    return " ".join(safe_text(kept, secrets=True).split())


def _check(repo: str, sha: str, item: object) -> str | tuple[str, str, list[str]]:
    """(fact, checked, files) of one finding, or why it is refused."""
    if not isinstance(item, dict):
        return "not an object"
    text = {}
    for key, limit in MAX_TEXT.items():
        raw = item.get(key)
        if not isinstance(raw, str) or len(raw) > limit or not 0 < len(clean := _clean(raw)) <= limit:
            return f"{key} must be 1 to {limit} characters"
        text[key] = clean
    files = item.get("files")
    if not isinstance(files, list) or not 0 < len(files) <= MAX_FILES or not all(isinstance(f, str) for f in files):
        return f"files must list 1 to {MAX_FILES} paths"
    try:
        files = normalise_owns(files)
        "".join(files).encode()  # a lone surrogate cannot reach git
    except ValueError:
        return "files must be paths inside the repo"
    for path in files:
        entry = git(repo, "ls-tree", "-z", sha, "--", path).stdout
        if not entry.startswith("100"):  # a regular file: no folder, link or submodule
            return safe_text(f"{path} is not a file on the task branch")
    return text["fact"], text["checked"], files


def save(conn: sqlite3.Connection, repo: str, task: dict, *, run_id: str, agent_id: str, findings: object) -> str:
    """Keep the good findings of one done report and say which were refused. A list, also an empty one, replaces
    the task's earlier unmerged findings. Ends with a commit."""
    if not isinstance(findings, list):
        return "Team findings ignored: findings is not a list."
    good, refused = [], []
    sha = branch_sha(repo, task["branch"])
    for n, item in enumerate(findings, 1):
        if n > MAX_PER_TASK:
            refused.append(f"#{n}: only {MAX_PER_TASK} per task")
            continue
        got = _check(repo, sha, item)
        if isinstance(got, str):
            refused.append(f"#{n}: {got}")
        else:
            good.append(got)
    pid, tid = task["project_id"], task["id"]
    db.begin_write(conn)
    conn.execute("UPDATE team_finding SET state = 'replaced', state_by = ? WHERE project_id = ? AND task_id = ?"
                 " AND state = 'active' AND base_commit IS NULL", (agent_id, pid, tid))
    count = conn.execute("SELECT COUNT(*) FROM team_finding WHERE project_id = ?", (pid,)).fetchone()[0]
    for n, (fact, checked, files) in enumerate(good, count + 1):  # rows are never deleted, so ids do not repeat
        conn.execute("INSERT INTO team_finding (project_id, id, task_id, run_id, agent_id, fact, checked, files,"
                     " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (pid, f"F-{n}", tid, run_id, agent_id, fact, checked, json.dumps(files), db.now()))
    conn.commit()
    return f"Team findings refused: {'; '.join(refused)}." if refused else ""


def merged(conn: sqlite3.Connection, project_id: str, task_id: str, commit: str) -> None:
    """The task merged: its findings are true on main from `commit` on. The caller commits."""
    conn.execute("UPDATE team_finding SET base_commit = ? WHERE project_id = ? AND task_id = ? AND state = 'active'",
                 (commit, project_id, task_id))


def _stale(repo: str, base: str, main: str, path: str, deadline: float) -> bool:
    """True when `path` is gone from `main`, or changed since `base` in more than CHANGED_SHARE of its lines."""
    def run(*args: str) -> str:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return git(repo, *args, timeout=left).stdout

    if not run("ls-tree", "-z", main, "--", path).startswith("100"):
        return True
    changed = run("diff", "--numstat", "--no-renames", base, main, "--", path).split()
    if not changed:
        return False
    if changed[0] == "-":  # binary
        return True
    empty = run("hash-object", "-t", "tree", "/dev/null").strip()
    lines = run("diff", "--numstat", "--no-renames", empty, base, "--", path).split()
    return int(changed[0]) + int(changed[1]) > CHANGED_SHARE * (int(lines[0]) if lines else 0)


def matching(conn: sqlite3.Connection, repo: str, main_branch: str, project_id: str, task_id: str,
             owns: list[str] | None, *, budget_s: float = READ_BUDGET_S) -> list[dict]:
    """The merged, fresh findings of other tasks about files under `owns`: exact files first, then files in an
    owned folder, newest first in each group. `matched` holds the files that fit. When git cannot say whether a
    finding is still true, it is left out."""
    if not owns:
        return []
    owns = normalise_stored(owns)  # a stored `./a.py` must rank as the file it is
    exact: list[dict] = []
    inside: list[dict] = []
    for row in conn.execute("SELECT * FROM team_finding WHERE project_id = ? AND task_id != ? AND state = 'active'"
                            " AND base_commit IS NOT NULL ORDER BY rowid DESC", (project_id, task_id)):
        files = json.loads(row["files"])
        matched = [f for f in files if overlaps(owns, [f])]
        if matched:
            found = {**dict(row), "files": files, "matched": matched}
            (exact if set(matched) & set(owns) else inside).append(found)
    deadline = time.monotonic() + budget_s
    fresh = []
    try:
        main = branch_sha(repo, main_branch, timeout=budget_s / 2)  # two git calls, inside the same budget
    except (GateError, OSError, ValueError):
        return []
    for found in (exact + inside)[:MAX_CHECKED]:
        try:
            if not any(_stale(repo, found["base_commit"], main, f, deadline) for f in found["files"]):
                fresh.append({**found, "fact": _clean(found["fact"]), "checked": _clean(found["checked"])})
        except (GateError, OSError, ValueError):  # TimeoutError is an OSError
            continue
    return fresh
