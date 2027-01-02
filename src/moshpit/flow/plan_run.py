"""When the plan pull request is opened and merged, one step at a look of the timer: the first one as soon as a task of
the project is to merge on GitHub, then one for each phase that ended. A phase is a roadmap milestone whose items are
all done; a project without milestones has one, when all its tasks are done.

Task merges wait until the first one is merged, or until GitHub's main lacks nothing of the project's main.

What a step said is kept as an audit row, so that a restart forgets nothing and the project page says why a pull
request waits: at once when a person has to act, else after two hours."""

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime

from moshpit import audit
from moshpit.events import EventBus
from moshpit.flow import forge_flow, github_wait, plan, plan_merge, plan_pr
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import branch_sha
from moshpit.flow.github_merge import Memory, Step
from moshpit.gates.errors import GateError
from moshpit.integrations import forge

log = logging.getLogger(__name__)

ACTION = "plan pr step"  # what the last step said; rows of `plan_pr.ACTION` stay the state of the pull request
TITLE = "Plan pull request"
_QUIET = ("nothing", "off")  # waits that are no news: there is nothing to do
_busy: set[str] = set()  # the projects whose step runs now
_busy_lock = threading.Lock()

_WHY = {
    "person": "It changes files that moshpit does not merge by itself{names}. A person merges it on GitHub.",
    "conflict": "It conflicts with GitHub's main{names}. A person merges it on GitHub.",
    "closed": "It was closed on GitHub. moshpit opens another one when the project's main changes.",
    "head_moved": "Its branch is at another commit than the one moshpit pushed.",
    "refused": "GitHub refused the merge. The audit log has its words. A person merges it on GitHub.",
    "merged": "It is merged on GitHub, but the project's main does not have it yet.",
}


def _repo(conn: sqlite3.Connection, project: dict) -> str | None:
    """The repository moshpit opens pull requests in for this project as it is set up now."""
    mode = forge_flow._wanted(conn, project)
    return mode.config.owner_repo if mode and mode.on and mode.config else None


def _said(conn: sqlite3.Connection, pid: str, repo: str) -> dict:
    return plan_pr._last(conn, pid, ACTION, "json_extract(detail, '$.repo') = ?", repo)


def _open(conn: sqlite3.Connection, pid: str, repo: str) -> bool:
    """A plan pull request was opened and the project's main does not have its merge yet."""
    return plan_pr._last_pr(conn, pid, repo).get("outcome", "merged") != "merged"


def _head(project: dict) -> str:
    try:
        return branch_sha(project["repo_path"], project["main_branch"])
    except GateError:  # git could not read the project repo
        return ""


def phase(conn: sqlite3.Connection, pid: str) -> str:
    """The phases that ended, as one word: another word means that one more ended."""
    ended = []
    milestones = conn.execute(  # one kept for later has no item yet: it is no phase
        "SELECT id FROM milestone m WHERE project_id = ? AND EXISTS (SELECT 1 FROM roadmap_item i WHERE"
        " i.project_id = m.project_id AND i.milestone_id = m.id) ORDER BY position", (pid,)).fetchall()
    for m in milestones:
        items = conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? AND milestone_id = ?", (pid, m["id"])).fetchall()
        if all(plan.item_done(conn, pid, i["id"]) for i in items):
            ended.append(f"{m['id']}:{len(items)}")  # with the count: it can get an item and end again
    if milestones:
        return ",".join(ended)
    states = [r["status"] for r in conn.execute("SELECT status FROM task WHERE project_id = ? AND status != 'cancelled'", (pid,))]
    return f"all:{len(states)}" if states and all(s == "done" for s in states) else ""


def _starts(conn: sqlite3.Connection, pid: str) -> bool:
    """A task of the project merges on GitHub, so the first pull request is due."""
    return conn.execute("SELECT 1 FROM task WHERE project_id = ? AND status != 'cancelled'"
                        " AND (merges_on_github = 1 OR pr_number IS NOT NULL)", (pid,)).fetchone() is not None


def due(conn: sqlite3.Connection, project: dict) -> bool:
    """Is there a step to take now? Read from the database and the project repo only."""
    pid, repo = project["id"], _repo(conn, project)
    if repo is None:
        return False
    if _open(conn, pid, repo):
        return True
    said = _said(conn, pid, repo)
    if said.get("outcome") == "stop" and said.get("head") == _head(project):
        return False  # nothing could be opened for this commit: a person changes the project's main first
    if not said.get("first"):
        return _starts(conn, pid)
    now = phase(conn, pid)
    return bool(now) and now != said.get("phase")


def projects(conn: sqlite3.Connection) -> list[str]:
    """The projects with a step to take."""
    return [r["id"] for r in conn.execute("SELECT * FROM project").fetchall() if due(conn, dict(r))]


def first_done(conn: sqlite3.Connection, project: dict) -> bool:
    """May tasks merge? Not before the first plan pull request is merged or was not needed."""
    repo = _repo(conn, project)
    return repo is None or bool(_said(conn, project["id"], repo).get("first"))  # None: the merge step says "off" itself


def step(conn: sqlite3.Connection, project: dict, *, memory: Memory, take_main: Callable[[], dict | None], now: datetime,
         bus: EventBus | None = None, merge_on_github: bool = False, runner: forge.Runner = forge.default_runner,
         stopping: threading.Event | None = None) -> bool:
    """One step for the project, when one is due and no other runs. True when its tasks may merge. Call it with no
    transaction open: it waits for the network."""
    if not merge_on_github:
        return True
    pid = project["id"]
    with _busy_lock:
        if pid in _busy:
            return False
        _busy.add(pid)
    try:
        if due(conn, project) and _take(conn, project, memory, take_main, now, runner, stopping):
            publish(bus, pid, "merge", outcome="waiting")
    except Exception:  # noqa: BLE001 - the next look tries again; the tasks wait as the last step said
        log.exception("the step of the plan pull request of %s did not run", pid)
        if conn.in_transaction:
            conn.rollback()
    finally:
        with _busy_lock:
            _busy.discard(pid)
    return first_done(conn, project)


def _take(conn: sqlite3.Connection, project: dict, memory: Memory, take_main: Callable[[], dict | None], now: datetime,
          runner: forge.Runner, stopping: threading.Event | None) -> bool:
    """True when a row was written."""
    pid, repo = project["id"], _repo(conn, project)
    if repo is None:
        return False
    said = _said(conn, pid, repo)
    stage, out = "merge", None
    if _open(conn, pid, repo):
        last = plan_pr._last_pr(conn, pid, repo)  # its own row: a later look cannot replace it
        refused = last.get("outcome") == "released" and last.get("why") == "refused"  # no second merge call by itself
        out = plan_merge.merge_plan_pr(conn, project, memory=memory, take_main=take_main, merge_on_github=True,
                                       runner=runner, stopping=stopping, look_only=refused)
        if refused and out.outcome == "wait":  # also a look GitHub did not answer: the page keeps the refusal
            return False
    if out is None or out == Step("stop", "closed"):  # a closed one: another, once the project's main moved
        stage = "open"
        out = plan_pr.open_plan_pr(conn, project, merge_on_github=True, runner=runner, stopping=stopping)
    if out.outcome == "held" or out.why == "off":
        return False
    # a merged one at the commit of the project's main: this phase has nothing more to open
    quiet = out.outcome == "done" or out.why in _QUIET or (stage == "open" and out == Step("wait", "merged"))
    outcome = "done" if quiet else out.outcome
    since = "" if quiet else said.get("since") or now.isoformat()
    opened = stage == "open" and quiet
    row = {"repo": repo, "stage": stage, "outcome": outcome, "why": out.why, "names": list(out.names),
           "told": outcome == "stop" or (outcome == "wait" and out.why != "settling"
                                         and (now - datetime.fromisoformat(since)).total_seconds() >= github_wait.TELL_AFTER_S),
           "since": since, "head": _head(project),
           # GitHub's main has all of the project's main, or the first pull request is merged
           "first": bool(said.get("first")) or out in (Step("done", "merged"), Step("wait", "nothing")),
           "phase": phase(conn, pid) if opened else said.get("phase", "")}
    if row == said:
        return False
    audit.record(conn, pid, ACTION, "project", pid, row, actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    return True


def text(said: dict) -> str:
    """The sentences for the person. `said`: a row of a step that waits or stopped."""
    names = f": {', '.join(said['names'])}" if said.get("names") else ""
    why, stop = said["why"], said["outcome"] == "stop"
    known = _WHY.get(why) or (github_wait._STOPS if stop else github_wait._WAITS).get(why)
    if known:
        reason = known.format(names=names)
    elif said.get("names"):  # a refused push: its own text
        reason = " ".join(said["names"]).rstrip(".") + "."
    else:
        reason = "moshpit cannot go on by itself." if stop else "moshpit is still waiting."
    what = "opened" if said["stage"] == "open" else "merged"
    start = f"The plan pull request is not {what}" + ("." if stop else f" after {github_wait.TELL_AFTER_S // 3600} hours.")
    end = "" if said.get("first") else " Task merges wait for it."
    return f"{start} {reason}{end}"


def on_page(conn: sqlite3.Connection, project: dict) -> list[dict]:
    """The plan pull request the person has to know of, for the project page."""
    repo = _repo(conn, project)
    said = _said(conn, project["id"], repo) if repo else {}
    if not said.get("told"):
        return []
    return [{"id": "", "title": TITLE, "text": text(said), "try_again": False}]

