"""The git commands of a merge of main, which moshpit's texts ask a builder to run.

A project's role files are its own and may allow only `git add` and `git commit`. So the run of a task gets these exact
commands added at its start, when its role may commit and nothing of the project says otherwise."""

import sqlite3

from moshpit import branchname
from moshpit.gates.engine import load_policy, match_action
from moshpit.workers.claude import may_commit

NEVER = ("lead", "planner", "reviewer")


def merge_commands(main: str) -> tuple[str, str, str]:
    return f"git merge {main}", "git merge --continue", "git merge --abort"


def added(conn: sqlite3.Connection, project_id: str, role_id: str, mode: str, tools: dict[str, list[str]],
          main: str) -> list[str]:
    """The allow entries a task run of this role gets on top of `tools`. None unless the role builds and may commit,
    is not the planner, the reviewer or the project's lead, and main has a plain branch name (so an entry holds no
    wildcard and no second command). A command is left out when the role's deny list or the pattern of a gate rule
    for risky calls that is not `auto` matches it. A rule without a pattern does not count."""
    policy = load_policy(conn, project_id)[0]
    if (mode != "build" or role_id in (*NEVER, policy.lead_role) or branchname.refusal(main)
            or not may_commit(tools.get("allow", []), tools.get("deny", []))):
        return []
    patterns = [*tools.get("deny", []), *(r.action_pattern for r in policy.rules if r.gate == "risky" and r.mode != "auto"
                                          and r.action_pattern and r.role_id in (None, role_id))]
    return [f"Bash({c})" for c in merge_commands(main)
            if not any(match_action(p, f"Bash({c})", whole_text=True, behind_path=True) for p in patterns)]
