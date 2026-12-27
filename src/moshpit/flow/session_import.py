"""The Claude Code sessions of a project that a person can pick from to import. The store is the one of the server
account: its CLAUDE_CONFIG_DIR, else ~/.claude. It is read only, through moshpit.sessions."""

import sqlite3
from dataclasses import replace
from pathlib import Path

from moshpit.privacy import scrub_paths
from moshpit.runs import transcript
from moshpit.sessions.locate import SessionInfo, list_sessions


def listed_sessions(c: sqlite3.Connection, project: dict) -> list[SessionInfo]:
    """The sessions of the repo and its worktrees, newest first, without those moshpit's own runs made: what they did
    is already in moshpit. A run of any project counts. No entry holds content or a home folder path."""
    own = {r["session_id"] for r in c.execute("SELECT session_id FROM run")}
    found = list_sessions(Path(project["repo_path"]), transcript.projects_root())
    return [replace(s, title=scrub_paths(s.title) or None, branch=scrub_paths(s.branch) or None)
            for s in found if s.id not in own]
