"""Open the plan pull request: the head of the project's main, as `plan/<number>`, when it has what GitHub's main lacks.
Nothing calls it yet. One step at a time per project: the caller sees to it.

The commit is read here from the project repo and never given by the caller. What it changes does not matter for opening:
a person can merge any of it. What moshpit may merge by itself is for the merge step to decide."""

import json
import sqlite3
import threading

from moshpit import audit, stops
from moshpit.flow import forge_flow
from moshpit.flow.gitio import branch_sha, git
from moshpit.flow.github_merge import Step
from moshpit.integrations import config, forge, forge_merge, plan_push

ACTION = "plan pr"  # one audit row for each pull request that was opened; the last one is the state
TRIES = 5  # plan branches that somebody else took, in one step
BODY = ("moshpit opened this pull request for what the project's main has and GitHub's main lacks. moshpit merges it "
        "only when every changed file is under .moshpit/; otherwise a person does.")


def _last(conn: sqlite3.Connection, pid: str, action: str, where: str = "1") -> dict:
    row = conn.execute(f"SELECT detail FROM audit_event WHERE project_id = ? AND action = ? AND {where}"
                       " ORDER BY id DESC LIMIT 1", (pid, action)).fetchone()
    return json.loads(row["detail"]) if row else {}


def open_plan_pr(conn: sqlite3.Connection, project: dict, *, merge_on_github: bool = False,
                 runner: forge.Runner = forge.default_runner, stopping: threading.Event | None = None) -> Step:
    """"done" (opened), "wait" (call again later), "stop" (a person has to act) or "held" (a stop). `names` of a refused
    push is its text for the person. Call it with no transaction open: it waits for the network."""
    pid, main = project["id"], project["main_branch"]
    mode = forge_flow._wanted(conn, project)
    if not merge_on_github or mode is None or not mode.on or mode.config is None:
        return Step("wait", "off")

    def ask() -> None:
        if (stopping is not None and stopping.is_set()) or stops.holds_posts(conn, pid):
            raise forge.Stopped

    try:
        ask()
        host = forge_merge.GitHubMerge(mode.config.owner_repo, mode.config.token(), forge.asked_first(runner, ask),
                                       mode.config.data_dir)
        opened = _last(conn, pid, ACTION)
        pull = host.pull(opened["pr"]) if opened else None
        if pull and pull.state == "open":
            return Step("wait", "open")
        head = branch_sha(project["repo_path"], main)
        if pull and not pull.merged and opened["commit"] == head:
            return Step("stop", "closed")
        # 0: main adds nothing; 1: it does; else git does not know GitHub's main: the next look brings it
        adds = git(project["repo_path"], "diff", "--quiet", f"{host.branch_head(main)}...{head}", check=False).returncode
        if adds != 1:
            return Step("wait", "nothing" if adds == 0 else "main")

        pushed = _last(conn, pid, plan_push.ACTION, "json_extract(detail, '$.code') IN ('OK', 'NO_NEW_COMMITS')")
        first = pushed["number"] + (pushed["commit"] != head) if pushed else 1  # a plan branch is never updated
        for number in range(first, first + TRIES):
            out = plan_push.push_plan(conn, project, number, head, stopping)
            if out["code"] not in ("PLAN_BRANCH_TAKEN", "BRANCH_DELETED"):
                break
        if out["code"] in ("STOPPED", "SERVER_STOPPED"):
            return Step("held", "stopped")
        if out["code"] not in ("OK", "NO_NEW_COMMITS"):
            return Step("stop" if out["outcome"] == "refused" else "wait", out["code"].lower(), (out["text"],))
        made = host.create_pr(f"plan/{number}", main, f"moshpit: plan files (plan/{number})", BODY, draft=False)
    except forge.Stopped:
        return Step("held", "stopped")
    except (forge.ForgeError, KeyError, TypeError, ValueError):  # ValueError: also a token file that cannot be used
        return Step("wait", "github")
    audit.record(conn, pid, ACTION, "project", pid,
                 {"outcome": "opened", "number": number, "pr": made["number"], "commit": head},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    return Step("done", "opened")
