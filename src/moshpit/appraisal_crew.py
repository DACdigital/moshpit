"""The writer of reviews in a project's crew: its role and agent file, added when the first review asks for one.

What the writer may do is set in code (appraisal_writer), so these files say who it is, not what it can reach.
"""

import json
import sqlite3
from importlib import resources
from pathlib import Path

from moshpit import appraisal_writer, db
from moshpit.flow.gitio import REPO_LOCK, commit_paths, git
from moshpit.gates.errors import GateError
from moshpit.loader import Definition, LoadError, load_definition
from moshpit.runs.manager import resolve_setup
from moshpit.safe_read import read_text_safe, unlink_under, write_new_under
from moshpit.sync import sync_project

NAME = "Liner Notes"


def _writer(c: sqlite3.Connection, pid: str) -> str | None:
    rows = c.execute("SELECT id, def_status FROM agent WHERE project_id = ? AND role_id = ? ORDER BY def_status != "
                     "'active', id", (pid, appraisal_writer.ROLE)).fetchall()
    if not rows:
        return None
    if rows[0]["def_status"] != "active":  # a person's choice: no second writer takes its place
        raise GateError(409, "REVIEW_WRITER_NOT_ACTIVE", f"The review writer ({rows[0]['id']}) is "
                        f"{rows[0]['def_status']}. Set it active to start a review.")
    return rows[0]["id"]


def _lead_model(c: sqlite3.Connection, pid: str) -> str:
    lead = c.execute("SELECT a.* FROM agent a JOIN project p ON p.id = a.project_id WHERE p.id = ? AND a.role_id ="
                     " p.lead_role ORDER BY a.def_status != 'active', a.id", (pid,)).fetchone()
    role = c.execute("SELECT r.* FROM role r JOIN project p ON p.id = r.project_id WHERE p.id = ? AND r.id ="
                     " p.lead_role", (pid,)).fetchone()
    return resolve_setup(dict(role), dict(lead) if lead else {})["model"]


def _files(c: sqlite3.Connection, pid: str, d: Definition) -> dict[str, tuple[tuple[str, ...], str, str]]:
    """relative path -> (folders, file name, text) of what is missing."""
    out: dict[str, tuple[tuple[str, ...], str, str]] = {}
    if appraisal_writer.ROLE not in d.roles:
        template = resources.files("moshpit").joinpath("template", "appraiser", "roles", "appraiser.md")
        text = read_text_safe(template, follow_symlinks=True)  # a package file, may be linked
        text = text.replace("model: sonnet", f"model: {json.dumps(_lead_model(c, pid))}", 1)
        name = f"{appraisal_writer.ROLE}.md"
        out[f".moshpit/roles/{name}"] = ((".moshpit", "roles"), name, text)
    taken = {a.stage_name for a in d.agents.values()}
    stage, n = NAME, 1
    while stage in taken:
        n += 1
        stage = f"{NAME} {n}"
    aid = f"A-{db.next_id(c, pid, 'agent'):02d}"
    while aid in d.agents:
        aid = f"A-{db.next_id(c, pid, 'agent'):02d}"
    text = f"---\nid: {aid}\nstage_name: {stage}\nrole: {appraisal_writer.ROLE}\nstatus: active\ncreated_by: moshpit\n---\n"
    out[f".moshpit/agents/{aid}.md"] = ((".moshpit", "agents"), f"{aid}.md", text)
    return out


def ensure_writer(c: sqlite3.Connection, pid: str, actor_id: str) -> str:
    """The id of the writer agent. A project without one gets its files, committed and synced. Commits `c`.

    Writes only on the main branch with no uncommitted change under .moshpit: the sync loads the whole folder, and a
    start of a review must not put a change live that nobody committed."""
    db.begin_write(c)  # the database lock first, then the repo (the lock order of a prompt edit)
    try:
        if found := _writer(c, pid):
            c.rollback()
            return found
        project = c.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
        repo = Path(project["repo_path"])
        with REPO_LOCK:
            aid = _add(c, pid, repo, project["main_branch"])
            sync_project(c, repo, actor_id=actor_id)
        return aid
    except BaseException:
        c.rollback()
        raise


def _add(c: sqlite3.Connection, pid: str, repo: Path, main_branch: str) -> str:
    if git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != f"refs/heads/{main_branch}":
        raise GateError(409, "NOT_ON_MAIN", f"The project folder is not on its main branch ({main_branch}), so the "
                        "review writer cannot be added. Switch it back first.")
    if git(repo, "status", "--porcelain", "--", ".moshpit").stdout.strip():
        raise GateError(409, "DEFINITION_UNCOMMITTED", ".moshpit has changes that are not committed. "
                        "Commit or drop them in the project repo first.")
    try:
        definition = load_definition(repo)
    except LoadError:
        raise GateError(422, "INVALID_DEFINITION", "The .moshpit files are invalid. Sync the project to see why."
                        ) from None
    wanted = _files(c, pid, definition)
    made: list[tuple[tuple[str, ...], str]] = []
    try:
        for parts, name, text in wanted.values():
            write_new_under(repo, parts, name, text.encode())
            made.append((parts, name))
        commit_paths(repo, list(wanted), "Add the writer of reviews to the crew")
    except BaseException:
        for parts, name in made:
            unlink_under(repo, parts, name)
        raise
    return next(name for parts, name, _ in wanted.values() if parts[-1] == "agents").removesuffix(".md")
