"""The part of a pull request's text that says what is in it: the files the task changed, and what the other commits are
when the branch carries some that GitHub's main does not have. It stands between two markers at the start of the text, so
that a later push can write it again and leave the rest alone."""

import re
import sqlite3

from moshpit.flow.gitio import branch_sha, git_bytes
from moshpit.flow.hygiene import shown
from moshpit.gates.errors import GateError
from moshpit.integrations import forge

START, END = "<!-- moshpit:changes -->", "<!-- /moshpit:changes -->"
FILES_MAX = 50  # names in the list; the rest is counted
NAME_MAX = 200
TASKS_MAX = 20
OWN = ".moshpit/"  # moshpit writes its plan and design files there
_COMMIT = re.compile(r"\x01([0-9a-f]{40,64})((?: [0-9a-f]{40,64})*)")  # a commit and its parents, as `git log` is asked


def _git(repo: str, *args: str) -> str:
    r = git_bytes(repo, *args)
    if r.returncode != 0:
        raise GateError(409, "GIT_FAILED", f"git {args[0]} failed")
    return r.stdout.decode("utf-8", "replace")


def part(conn: sqlite3.Connection, project: dict, sha: str, github_main: str | None) -> str:
    """The text for the commit `sha` of a task branch, with its markers. `github_main`: GitHub's main at this push, or None.
    "" when the project's repo cannot be read: the pull request then has only the text of the task."""
    repo = project["repo_path"]
    try:
        main = branch_sha(repo, project["main_branch"])
        files = [f for f in _git(repo, "diff", "--name-only", "--no-renames", "-z", f"{main}...{sha}").split("\0") if f]
        lines = [_files(files)]
        start = _git(repo, "merge-base", main, sha).strip()
        if other := _others(conn, project["id"], repo, start, github_main):
            lines += ["", other]
    except GateError:
        return ""
    return "\n".join([START, *lines, END])


def _files(files: list[str]) -> str:
    if not files:
        return "This task changes no file."
    names = [f"- {_name(f)}" for f in files[:FILES_MAX]]
    if len(files) > FILES_MAX:
        names.append(f"- and {len(files) - FILES_MAX} more")
    return "\n".join([f"Files this task changed ({len(files)}):", *names])


def _name(file: str) -> str:
    """A file name as code. An agent chose it: it must not end the code, the list or this part of the text."""
    text = forge.neutralise(forge.clean(shown(file))).replace("<!--", "<\u200d!--")
    text = (text if len(text) <= NAME_MAX else text[:NAME_MAX] + "…") or "(a name that is not shown)"
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _others(conn: sqlite3.Connection, pid: str, repo: str, start: str, github_main: str | None) -> str:
    """One sentence about the commits of the project's main that come along. "" when there is none, or when GitHub's main
    is not known in the project."""
    # A commit the project does not have: which commits GitHub has is then not known.
    if not github_main or git_bytes(repo, "cat-file", "-e", f"{github_main}^{{commit}}").returncode != 0:
        return ""
    merged = {r["sha"]: r["object_id"] for r in conn.execute(
        "SELECT object_id, json_extract(detail, '$.commit') AS sha FROM audit_event WHERE project_id = ?"
        " AND action = 'merged task'", (pid,))}
    ahead = set(_git(repo, "rev-list", f"{github_main}..{start}").split())
    tasks: list[str] = []
    own = rest = False
    log = _git(repo, "log", "--first-parent", "--name-only", "--no-renames", "-z", "--format=%x01%H %P", f"{github_main}..{start}")
    commits: list[tuple[str, list[str], list[str]]] = []
    for field in log.split("\0"):
        if m := _COMMIT.fullmatch(field.rstrip(" ")):
            commits.append((m[1], m[2].split(), []))
        elif name := field.removeprefix("\n"):
            commits[-1][2].append(name)
    for commit, parents, files in commits:
        if commit in merged:
            tasks.insert(0, merged[commit])  # the oldest first
        elif not files or (len(parents) > 1 and parents[1] not in ahead):
            continue  # nothing of its own: an empty commit, or a merge that takes in what GitHub's main has
        elif all(n.startswith(OWN) for n in files):
            own = True
        else:
            rest = True
    what = ["moshpit's plan and design files"] if own else []
    if tasks:
        more = f" and {len(tasks) - TASKS_MAX} more" if len(tasks) > TASKS_MAX else ""
        what.append(f"the earlier task{'s' if len(tasks) > 1 else ''} {', '.join(tasks[:TASKS_MAX])}{more}")
    if rest:
        what.append("other work on the project's main")
    if not what:
        return ""
    return f"The other commits are not on GitHub's main yet: {'; '.join(what)}."


def replaced(body: str, new: str) -> str | None:
    """The body with this part written again and the rest as it is. None when it does not have both markers once and in
    order: a person changed them, and what stands between them can be the person's."""
    before, _, rest = body.partition(START)
    _, _, after = rest.partition(END)
    if body.count(START) != 1 or body.count(END) != 1 or END in before:
        return None
    return before + new + after
