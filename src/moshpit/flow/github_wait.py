"""What the timer of the merge on GitHub looks at, and what it last said. The merge step (`github_merge`) answers "wait"
or "stop"; here that answer is kept as an audit row of the merge gate, so that a restart forgets nothing and the person
is told: at once when a person has to decide, else after two hours."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from moshpit import audit
from moshpit.flow import forge_flow
from moshpit.flow.github_merge import Step
from moshpit.integrations import config

ACTION = "github merge wait"
EVERY_S = 60  # a green check list has to last two minutes, so this reads it often enough
TELL_AFTER_S = 2 * 3600
# Refusals of a local rule that end by themselves or by the person's next step in the project folder: tried again.
_PASSING = frozenset({"REPO_DIRTY", "WRONG_BRANCH", "GIT_FAILED", "MERGE_SCAN_FAILED", "MERGE_CHECK_ERROR", "MAIN_MOVED",
                      "MERGE_CHECK_RUNNING"})
_AT_ONCE = ("rule", "merged_rule", "check_error")  # waits the person hears of without the two hours
_ON_GITHUB = ("take_back", "newer_work", "merged_base", "merged_head", "merged_rule")  # reasons that come after GitHub merged

_WAITS = {
    "off": "moshpit does not merge on GitHub for this project as it is set up now.",
    "no_pull_request": "The task has no pull request yet.",
    "main": "GitHub's main could not be taken into the project.",
    "review": "moshpit's approving review is not on the pull request.",
    "unreadable": "The checks of the commit cannot be read.",
    "running": "Checks are still running{names}.",
    "empty": "The commit has no checks. If this repository has none, a person can say so with no_checks in the forge "
             "section of integrations.yaml.",
    "settling": "The checks have not been unchanged for two minutes yet.",
    "draft": "The pull request is still a draft.",
    "changed": "Something changed while moshpit was reading.",
    "github": "GitHub does not answer.",
    "no_answer": "GitHub did not answer the merge call, so moshpit asks what happened first.",
    "take_back": "It is merged on GitHub, but the project's main does not have it yet.",
    "rule": "{names} moshpit tries again every minute.",
    "check_error": "The merge check could not run. moshpit tries again every minute.",
    "merged_rule": "It is merged on GitHub. {names} moshpit tries again every minute.",
    "refused_once": "GitHub refused the merge once, so moshpit reads the pull request again.",
}
_STOPS = {
    "failed": "A check failed{names}.",
    "merge_check": "The merge check failed{names}.",
    "refused": "GitHub refused the merge. The audit log has its words.",
    "head_moved": "The pull request is at another commit than the approved one.",
    "base": "The pull request does not go into the project's main branch.",
    "closed": "The pull request is closed.",
    "merged_base": "It is merged on GitHub, but into another branch than the project's main branch.",
    "merged_head": "It is merged on GitHub, but at another commit than the approved one.",
    "merged_rule": "It is merged on GitHub, but a rule of moshpit refuses to finish the task{names}",
    "newer_work": "It is merged on GitHub, but the task branch has newer work.",
    "not_in_review": "The task is no longer in review.",
    "rule": "A rule of moshpit refuses the merge{names}",  # the refusal ends with its own dot
}


def refusal(code: str) -> str:
    """What a local rule's refusal means for the timer: "wait" or "stop"."""
    return "wait" if code in _PASSING else "stop"


def settled(step: Step) -> Step:
    """The merge check that could not run is no verdict on the commit, so it is not a stop."""
    if step.why == "merge_check" and step.names == ("error",):
        return Step("wait", "check_error")
    return step


def due(conn: sqlite3.Connection, pid: str | None = None) -> list[dict]:
    """The tasks that wait to be merged on GitHub: in review, on that way, and the latest merge gate approved."""
    rows = conn.execute(
        "SELECT t.project_id, t.id, t.title, a.id AS gate, a.decided_at, a.decider_kind, a.decided_by, a.payload"
        " FROM task t JOIN approval a ON a.project_id = t.project_id AND a.rowid = (SELECT MAX(rowid) FROM approval"
        " WHERE project_id = t.project_id AND task_id = t.id AND gate = 'merge')"
        " WHERE t.status = 'review' AND (t.merges_on_github = 1 OR t.pr_number IS NOT NULL) AND a.status = 'approved'"
        " AND (? IS NULL OR t.project_id = ?) ORDER BY t.rowid", (pid, pid))
    return [{**dict(r), "payload": json.loads(r["payload"] or "{}")} for r in rows]


def _merges(conn: sqlite3.Connection, project: dict) -> bool:
    """moshpit merges on GitHub for the project as it is set up now: not in supervised mode or with a forge section that
    is off."""
    mode = forge_flow._wanted(conn, project)
    return bool(mode and mode.on)


def on_its_way(conn: sqlite3.Connection, project: dict, tid: str) -> bool:
    """The merge step merges this task now: it waits for that, and moshpit merges on GitHub for the project. Else the
    gate's card says that nothing was merged."""
    return _merges(conn, project) and any(t["id"] == tid for t in due(conn, project["id"]))


def last(conn: sqlite3.Connection, pid: str, tid: str, gate: str) -> dict:
    """What was last said for this merge gate, else {}."""
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?"
                       " AND json_extract(detail, '$.gate') = ? ORDER BY id DESC LIMIT 1", (pid, tid, ACTION, gate)).fetchone()
    return json.loads(row["detail"]) if row else {}


def record(conn: sqlite3.Connection, task: dict, outcome: str, why: str, names: tuple[str, ...], now: datetime,
           *, merged: bool = False) -> bool:
    """Keep the answer of a step when it is not the one kept already. True when a row was written; the caller commits."""
    pid, tid, gate = task["project_id"], task["id"], task["gate"]
    was = last(conn, pid, tid, gate)
    waited = (now - datetime.fromisoformat(task["decided_at"])).total_seconds()
    # "settling" is the one reason that is over by the next look: after a restart it must not be what the person reads
    told = (why in _AT_ONCE or bool(was.get("told") and was.get("why") not in _AT_ONCE)
            or (outcome == "wait" and why != "settling" and waited >= TELL_AFTER_S))
    now_said = {"gate": gate, "outcome": outcome, "why": why, "names": list(names), "told": told}
    if merged:  # a person merged it and it could not be taken over: not tried again by itself
        now_said["merged"] = True
    if was == now_said:
        return False
    audit.record(conn, pid, ACTION, "task", tid, now_said, actor_type="moshpit", actor_id="moshpit")
    return True


def text(said: dict) -> str:
    """The sentences for the person. `said`: what `last` gave."""
    names = f": {', '.join(said['names'])}" if said.get("names") else ""
    why = said["why"]
    reason = " ".join(said.get("names") or [])
    reason = reason[:1].upper() + reason[1:]
    if why in _ON_GITHUB:  # GitHub has the merge: "not merged" would say the opposite
        if said["outcome"] == "stop":
            return _STOPS[why].format(names=names)
        start = "" if why in _AT_ONCE else f"Not finished after {TELL_AFTER_S // 3600} hours. "
        return start + _WAITS[why].format(names=reason)
    if said["outcome"] == "stop":
        return f"Not merged on GitHub. {_STOPS.get(why, 'moshpit cannot merge it.').format(names=names)}"
    if why in _AT_ONCE:
        return f"Not merged on GitHub yet. {_WAITS[why].format(names=reason)}"
    return (f"Not merged on GitHub after {TELL_AFTER_S // 3600} hours. "
            f"{_WAITS.get(why, 'moshpit is still waiting.').format(names=names)}")


def again(conn: sqlite3.Connection, task: dict, actor: str) -> None:
    """A person asks for another try: the answer that was kept no longer stands. The caller commits."""
    audit.record(conn, task["project_id"], ACTION, "task", task["id"],
                 {"gate": task["gate"], "outcome": "again", "why": "", "names": [], "told": False},
                 actor_type="human", actor_id=actor)


def shown(said: dict, merges: bool) -> dict | None:
    """What the person sees of the last answer, or None: nothing to know yet. `merges`: moshpit still merges on GitHub
    for the project; if not, there is nothing to try again."""
    if not (said.get("told") or said.get("outcome") == "stop"):
        return None
    if merges:
        return {"text": text(said), "try_again": said["outcome"] == "stop"}
    start = "It is merged on GitHub, but not finished." if said["why"] in _ON_GITHUB else "Not merged on GitHub."
    return {"text": f"{start} {_WAITS['off']}", "try_again": False}


@dataclass
class Card:
    wait: dict | None  # what `shown` gave
    moving: bool  # the merge step has it and did not stop: an earlier reason why it was not merged no longer holds


def cards(conn: sqlite3.Connection, project_id: str) -> dict[str, Card]:
    """Each merge gate that waits to be merged on GitHub."""
    waiting = due(conn, project_id)
    if not waiting:
        return {}
    merges = _merges(conn, dict(conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()))
    out = {}
    for task in waiting:
        said = last(conn, project_id, task["id"], task["gate"])
        out[task["gate"]] = Card(shown(said, merges), merges and said.get("outcome") != "stop")
    return out


def _posting_off(conn: sqlite3.Connection, pid: str) -> bool:
    try:
        return not config.review_posting_enabled(config.data_dir_of(conn), pid)
    except config.ConfigError:  # nothing is posted then either
        return True


def on_page(conn: sqlite3.Connection, project: dict) -> list[dict]:
    """The waiting merges the person has to know of, and the missing setup step, for the project page."""
    pid = project["id"]
    waiting = due(conn, pid)
    merges = bool(waiting) and _merges(conn, project)
    out = []
    if merges and _posting_off(conn, pid):
        out.append({"id": "", "title": "Review posting is off", "try_again": False,
                    "text": "Nothing is merged on GitHub while review posting is off (review_posting in "
                            "integrations.yaml): moshpit's approving review has to be on the pull request."})
    for task in waiting:
        if wait := shown(last(conn, pid, task["id"], task["gate"]), merges):
            out.append({"id": task["id"], "title": task["title"], **wait})
    return out
