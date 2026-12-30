"""Merge the plan pull request that `plan_pr` opened: one step, which the caller repeats while it says "wait". One step at
a time per project, opening included: `plan_run` sees to it.

moshpit merges it by itself only when every file the merge changes is one of its records. A settings file, the gate
rules or a file outside the definition folder waits for a person, who merges on GitHub.

The merge is claimed (an audit row) before the merge call. A claim whose answer was lost stays, and the next step asks
GitHub first."""

import sqlite3
import threading
from collections.abc import Callable

from moshpit import audit, db, stops
from moshpit.flow import forge_flow, github_merge, merge_checks, merge_guard, plan_pr
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git
from moshpit.flow.github_merge import Memory, Step
from moshpit.flow.hygiene import display_keys
from moshpit.gates.errors import GateError
from moshpit.integrations import forge, forge_merge

# What moshpit writes itself. Everything else in the definition folder says what the agents are told and may run.
RECORD_FILES = (b".moshpit/decisions.md", b".moshpit/roadmap.yaml")
RECORD_FOLDERS = (b".moshpit/discovery/", b".moshpit/design/", b".moshpit/specs/")
# Settings that live among the records: what the source fetcher may call, and what discovery asks.
SETTINGS = (b".moshpit/discovery/sources.yaml", b".moshpit/discovery/question-bank.yaml")
# What agent tools read as their instructions, in any folder.
INSTRUCTIONS = (b"claude.md", b"agents.md", b"gemini.md", b".cursorrules")
PLAIN = (b"100644", merge_guard.ABSENT)  # a link, a program or a submodule is no record


def _setting(path: bytes) -> bool:
    """Also a tool's or editor's settings by name, inside the definition folder."""
    low = path.lower()  # on a disk that ignores case, another spelling is the same file
    return low in SETTINGS or low.rpartition(b"/")[2] in INSTRUCTIONS or merge_guard.is_config(path.partition(b"/")[2])


def for_a_person(changes: list[merge_guard.Change]) -> list[str]:
    """The changed files that moshpit does not merge by itself."""
    return [c.path.decode(errors="replace") for c in changes
            if _setting(c.path) or not (c.new in PLAIN and (c.path in RECORD_FILES or c.path.startswith(RECORD_FOLDERS)))]


def merge_plan_pr(conn: sqlite3.Connection, project: dict, *, memory: Memory, take_main: Callable[[], dict | None],
                  merge_on_github: bool = False, runner: forge.Runner = forge.default_runner,
                  stopping: threading.Event | None = None, look_only: bool = False) -> Step:
    """`take_main`: `github_main.take` for this project. Call it with no transaction open: it waits for the network.
    `look_only`: take a merge that GitHub has, and send no merge call ("wait", "not_merged")."""
    pid = project["id"]
    mode = forge_flow._wanted(conn, project)
    if not merge_on_github or mode is None or not mode.on or mode.config is None:
        return Step("wait", "off")

    def ask() -> None:
        if (stopping is not None and stopping.is_set()) or stops.holds_posts(conn, pid):
            raise forge.Stopped
        if forge_flow._wanted(conn, project) != mode:  # read again: the calls take long
            raise plan_pr._Off

    try:
        ask()
        last = plan_pr._last_pr(conn, pid, mode.config.owner_repo)
        if not last:
            return Step("wait", "no_pull_request")
        if last["outcome"] == "merged":
            return Step("wait", "nothing")
        state = {k: last[k] for k in ("repo", "number", "pr", "commit")}
        host = forge_merge.GitHubMerge(mode.config.owner_repo, mode.config.token(), forge.asked_first(runner, ask),
                                       mode.config.data_dir)
        pull = host.pull(state["pr"])
        if pull.merged and pull.base != project["main_branch"]:
            return Step("stop", "base")
        if pull.merged:  # by a claim whose answer was lost, or by a person: either way main has it
            return _take_back(conn, project, state, str(pull.merge_commit), take_main, ask)
        if look_only:
            return Step("wait", "not_merged")
        if last["outcome"] == "claimed":
            _record(conn, pid, {"outcome": "released", **state, "why": "not merged"})
        return _merge(conn, project, state, pull, host, no_checks=mode.config.no_checks,
                      unchanged=lambda: forge_flow._wanted(conn, project) == mode, memory=memory, take_main=take_main,
                      ask=ask)
    except plan_pr._Off:
        return Step("wait", "off")
    except forge.Stopped:
        return Step("held", "stopped")
    except GateError:  # git could not read the project repo
        return Step("wait", "main")
    except (forge.ForgeError, ValueError):  # ValueError: a token file that cannot be used
        return Step("wait", "github")


def _merge(conn: sqlite3.Connection, project: dict, state: dict, pull: forge_merge.Pull, host: forge_merge.GitHubMerge, *,
           no_checks: bool, unchanged: Callable[[], bool], memory: Memory, take_main: Callable[[], dict | None], ask: Callable[[], None]) -> Step:
    pid, repo, main, sha = project["id"], project["repo_path"], project["main_branch"], state["commit"]
    number = state["pr"]

    def not_ours(pull: forge_merge.Pull) -> Step | None:
        if pull.state != "open":
            return Step("stop", "closed")
        if pull.head != sha:
            return Step("stop", "head_moved")
        if pull.base != main:
            return Step("stop", "base")
        return Step("wait", "draft") if pull.draft else None

    if out := not_ours(pull):
        return out
    took = take_main()
    if took is None or took["outcome"] not in ("taken", "same"):
        return Step("held", "stopped") if took and took["outcome"] == "held" else Step("wait", "main")
    with REPO_LOCK:  # what the merge commit would change on GitHub's main
        seen = merge_guard.preview(repo, took["commit"], sha)
    if seen.conflict:
        return Step("stop", "conflict", tuple(display_keys(seen.files)))
    if names := for_a_person(seen.changes):
        return Step("stop", "person", tuple(display_keys(names)))

    # Everything below is read now, right before the claim: no stored answer decides.
    key = f"plan/{state['number']}"
    try:
        got = host.checks(sha)
    except forge.ForgeError:
        memory.forget(key)
        return Step("wait", "unreadable")
    said = merge_checks.decide(got, no_checks=no_checks,
                               unchanged_for=memory.unchanged_for(key, merge_checks.snapshot(sha, got)))
    if said.verdict != "go":
        return Step(said.verdict, said.why, said.names)
    if host.branch_head(main) != took["commit"]:
        return Step("wait", "main")
    if out := not_ours(host.pull(number)):  # also one merged since the first read: it is closed, the next step takes it
        return out

    db.begin_write(conn)
    try:
        if stops.holds_posts(conn, pid):
            raise forge.Stopped
        if not unchanged():  # the settings, since the last call
            return Step("wait", "changed")
        _record(conn, pid, {"outcome": "claimed", **state})
    finally:
        if conn.in_transaction:
            conn.rollback()
    try:
        commit = host.merge(number, sha)
    except forge.Stopped:
        _record(conn, pid, {"outcome": "released", **state, "why": "stopped"})  # the call was not sent
        raise
    except forge.ForgeError as e:
        if e.status in github_merge._REFUSED:
            _record(conn, pid, {"outcome": "released", **state, "why": "refused",
                                "words": forge.safe_reason(str(e), host.token)})
            return Step("stop", "refused")
        return Step("wait", "no_answer")
    return _take_back(conn, project, state, commit, take_main, ask)


def _record(conn: sqlite3.Connection, pid: str, detail: dict) -> None:
    audit.record(conn, pid, plan_pr.ACTION, "project", pid, detail, actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def _take_back(conn: sqlite3.Connection, project: dict, state: dict, merge_commit: str,
               take_main: Callable[[], dict | None], ask: Callable[[], None]) -> Step:
    """GitHub has the merge. It is done once the project's main has it too."""
    ask()  # a stop now leaves the claim, and a later step finishes
    took = take_main()
    if took and took["outcome"] == "held":
        return Step("held", "stopped")
    repo = project["repo_path"]
    with REPO_LOCK:
        main = branch_sha(repo, project["main_branch"])
        if git(repo, "merge-base", "--is-ancestor", merge_commit, main, check=False).returncode != 0:
            return Step("wait", "take_back")
    _record(conn, project["id"], {"outcome": "merged", **state, "merge_commit": merge_commit})
    return Step("done", "merged")
