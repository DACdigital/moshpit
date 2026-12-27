"""The writer of reviews in a project's crew: its role and agent file, added when the first review asks for one.

What the writer may do is set in code (appraisal_writer), so these files say who it is, not what it can reach.
"""

import json
import sqlite3
from importlib import resources
from pathlib import Path

from moshpit import appraisal_writer, audit, db
from moshpit.flow.gitio import REPO_LOCK, GitReadError, branch_sha, commit_paths, git, head_blob
from moshpit.gates.errors import GateError
from moshpit.loader import Definition, LoadError, agent_from_text, load_definition, role_from_text
from moshpit.runs.manager import resolve_setup
from moshpit.safe_read import ReadError, read_bytes_under, read_text_safe, unlink_under, write_new_under
from moshpit.sync import add_role_row, count_agent_ids, upsert_agent

NAME = "Liner Notes"
ROLE_FILE = f"{appraisal_writer.ROLE}.md"


def _writer(c: sqlite3.Connection, pid: str) -> str | None:
    rows = c.execute("SELECT id, def_status FROM agent WHERE project_id = ? AND role_id = ? ORDER BY def_status != "
                     "'active', id", (pid, appraisal_writer.ROLE)).fetchall()
    if not rows:
        return None
    if rows[0]["def_status"] != "active":
        _refuse_inactive(rows[0]["id"], rows[0]["def_status"])
    return rows[0]["id"]


def _refuse_inactive(aid: str, status: str) -> None:
    """A person's choice: no second writer takes its place."""
    raise GateError(409, "REVIEW_WRITER_NOT_ACTIVE", f"The review writer ({aid}) is {status}. Set it active to start "
                    "a review.")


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
        out[f".moshpit/roles/{ROLE_FILE}"] = ((".moshpit", "roles"), ROLE_FILE, text)
    taken = {a.stage_name for a in d.agents.values()}
    taken |= {r[0] for r in c.execute("SELECT stage_name FROM agent WHERE project_id = ?", (pid,))}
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
    """The id of the writer agent. A project without one in the database gets the one its files name, else new files,
    committed. Commits `c`.

    Only the writer's role and agent are loaded, each as HEAD of the main branch holds it: never the whole definition
    (`sync_project`), or a start of a review would activate whatever else lies in the checkout (as in prompt_edit)."""
    db.begin_write(c)  # the database lock first, then the repo (the lock order of a prompt edit)
    try:
        if found := _writer(c, pid):
            c.rollback()
            return found
        project = c.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
        with REPO_LOCK:
            aid = _add(c, project, actor_id)
        c.commit()
        return aid
    except BaseException:
        c.rollback()
        raise


def _add(c: sqlite3.Connection, project: sqlite3.Row, actor_id: str) -> str:
    pid, repo, main_branch = project["id"], Path(project["repo_path"]), project["main_branch"]
    if git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != f"refs/heads/{main_branch}":
        raise GateError(409, "NOT_ON_MAIN", f"The project folder is not on its main branch ({main_branch}), so the "
                        "review writer cannot be added. Switch it back first.")
    try:
        d = load_definition(repo)
    except LoadError:
        raise GateError(422, "INVALID_DEFINITION", "The .moshpit files are invalid. Sync the project to see why."
                        ) from None
    listed = sorted((a for a in d.agents.values() if a.role == appraisal_writer.ROLE),
                    key=lambda a: (a.status != "active", a.id))
    if listed and listed[0].status != "active":
        _refuse_inactive(listed[0].id, listed[0].status)
    has_role = c.execute("SELECT 1 FROM role WHERE project_id = ? AND id = ?",
                         (pid, appraisal_writer.ROLE)).fetchone()
    if not has_role and appraisal_writer.ROLE in d.roles:  # before anything is written
        _committed(repo, "roles", ROLE_FILE)
    wanted = {} if listed else _files(c, pid, d)
    if wanted:
        _write(repo, wanted)
    aid = listed[0].id if listed else next(n for p, n, _ in wanted.values() if p[-1] == "agents").removesuffix(".md")
    loaded = [f".moshpit/agents/{aid}.md"]
    agent = agent_from_text(f"{aid}.md", _committed(repo, "agents", f"{aid}.md"))
    if not has_role:
        add_role_row(c, pid, role_from_text(ROLE_FILE, _committed(repo, "roles", ROLE_FILE)), db.now())
        loaded.append(f".moshpit/roles/{ROLE_FILE}")
    if c.execute("SELECT 1 FROM agent WHERE project_id = ? AND stage_name = ? AND id != ?",
                 (pid, agent.stage_name, aid)).fetchone():
        raise GateError(409, "DEFINITION_NOT_SYNCED", f"The stage name of the review writer ({aid}) is another agent's "
                        "here. Sync the project first.")
    upsert_agent(c, pid, agent, db.now())
    count_agent_ids(c, pid, [aid])
    commit = branch_sha(repo, main_branch)
    _move_synced(c, pid, repo, commit, {*loaded, *wanted})
    audit.record(c, pid, "added the review writer", "agent", aid, {"files": sorted(loaded), "commit": commit},
                 actor_id=actor_id)
    return aid


def _write(repo: Path, wanted: dict[str, tuple[tuple[str, ...], str, str]]) -> None:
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


def _committed(repo: Path, folder: str, name: str) -> str:
    """The text of the file, when the checkout holds exactly what HEAD does. Hold REPO_LOCK."""
    rel = f".moshpit/{folder}/{name}"
    try:
        raw = read_bytes_under(repo, (".moshpit", folder), name)
        if raw == head_blob(repo, rel):
            return raw.decode("utf-8")
    except (ReadError, GitReadError, UnicodeDecodeError):
        pass
    raise GateError(409, "DEFINITION_UNCOMMITTED", f"{rel} is not committed as it is. Commit or drop the change in the "
                    "project repo first.")


def _move_synced(c: sqlite3.Connection, pid: str, repo: Path, commit: str, loaded: set[str]) -> None:
    """`synced_commit` moves only when the writer's files are all that changed since: a run records it as the
    definition it used."""
    synced = c.execute("SELECT synced_commit FROM project WHERE id = ?", (pid,)).fetchone()[0]
    if not synced:
        return
    r = git(repo, "diff", "--name-only", "--no-renames", synced, commit, "--", ".moshpit", check=False)
    if r.returncode == 0 and set(r.stdout.splitlines()) <= loaded:
        c.execute("UPDATE project SET synced_commit = ? WHERE id = ?", (commit, pid))
