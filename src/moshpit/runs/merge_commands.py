"""The git commands of a merge of main, which moshpit's texts ask a builder to run.

A project's role files are its own and may allow only `git add` and `git commit`. So the run of a task gets these exact
commands added at its start, when its role may commit and nothing of the project says otherwise."""

import sqlite3

from moshpit import branchname
from moshpit.gates.engine import load_policy, match_action

COMMIT = "Bash(git commit*)"
NEVER = ("lead", "planner", "reviewer")


def merge_commands(main: str) -> tuple[str, str, str]:
    return f"git merge {main}", "git merge --continue", "git merge --abort"


def added(conn: sqlite3.Connection, project_id: str, role_id: str, mode: str, tools: dict[str, list[str]],
          main: str) -> list[str]:
    """The allow entries a task run of this role gets on top of `tools`. None unless the role builds and may commit,
    and main has a plain branch name (so an entry holds no wildcard and no second command). A command that the role's
    deny list names, or a gate rule other than `auto`, is left out. A rule with no pattern counts only when it is
    `deny`: any other is the mode of every call that no rule names."""
    if mode != "build" or role_id in NEVER or COMMIT not in tools.get("allow", []) or branchname.refusal(main):
        return []
    rules = [r for r in load_policy(conn, project_id)[0].rules if r.gate == "risky" and r.role_id in (None, role_id)]

    def open_(command: str) -> bool:
        action = f"Bash({command})"
        if any(match_action(d, action, whole_text=True, behind_path=True) for d in tools.get("deny", [])):
            return False
        return not any(r.mode != "auto" and match_action(r.action_pattern, action, whole_text=True, behind_path=True)
                       if r.action_pattern else r.mode == "deny" for r in rules)

    return [f"Bash({c})" for c in merge_commands(main) if open_(c)]
