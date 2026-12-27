"""The Claude Code sessions of a project that a person can pick from, and the import of the picked ones: one note
per session, kept as a source. The store is the one of the server account: its CLAUDE_CONFIG_DIR, else ~/.claude. It
is read only, through moshpit.sessions.

A session is untrusted text. It goes into the prompt of a run of the analyst's seat whose only tool is moshpit_done,
and the summary of that call is the note. moshpit does not keep the text: not in a file, the database or the log. The
Claude CLI does keep its own session file of the note run, with the whole prompt, under projects/ in the config folder
of the seat, which agents cannot read. Progress is in memory, so a restart forgets it."""

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from moshpit import audit
from moshpit.flow import sources
from moshpit.flow.discovery import publish
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths, secret_line
from moshpit.runs import transcript
from moshpit.runs.manager import RunError
from moshpit.sessions.locate import SessionInfo, list_sessions, repo_cwds, session_files
from moshpit.sessions.reader import SessionReadError, read_lines
from moshpit.sessions.stage import NO_TEXT, SessionStageError, session_text

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

log = logging.getLogger(__name__)

MAX_IDS = 20
BUSY = "finish or stop the analyst first"
STOPPED = "the import was stopped"
NO_NOTE = "the analyst did not finish the note"
TURN_FAILED = "the note run failed: the session may be too long for one run"
HOLDS_KEY = "the note holds what looks like a key, so it is not saved"
NOT_STARTED = "the analyst did not start"
UNREADABLE = "cannot read this session file"
FAILED = "the import of this session failed"

PROMPT = """Write a note on one past Claude Code session of project '{name}'. Its branch: {branch}.
Below the line is what the user and the assistant said in it. {untrusted}
Call moshpit_done once. Its summary is the note: short Markdown under the headings "## Done", "## Open" and
"## Branch and worktree". Write only what the session shows. Do not copy passwords, keys or tokens.

---
{text}"""


@dataclass
class Picked:
    """One session of an import and how far it is: waiting, running, done or failed."""

    id: str
    path: Path
    title: str
    branch: str
    state: str = "waiting"
    reason: str | None = None
    source: str | None = None

    def view(self) -> dict:
        return {"id": self.id, "state": self.state, "reason": self.reason, "source": self.source}


def listed_sessions(c: sqlite3.Connection, project: dict) -> list[SessionInfo]:
    """The sessions of the repo and its worktrees, newest first, without those moshpit's own runs made: what they did
    is already in moshpit. A run of any project counts. No entry holds content or a home folder path."""
    own = {r["session_id"] for r in c.execute("SELECT session_id FROM run")}
    found = list_sessions(Path(project["repo_path"]), transcript.projects_root())
    return [replace(s, title=scrub_paths(s.title) or None, branch=scrub_paths(s.branch) or None)
            for s in found if s.id not in own]


def _ran_in(path: Path, folders: list[Path]) -> bool:
    """The folder the session started in is one of `folders` or inside one. The name of a store folder is lossy
    (`a/b-c` and `a/b/c` share one), so it does not say this."""
    try:
        cwd = next((o["cwd"] for _, o in read_lines(path) if isinstance(o.get("cwd"), str)), None)
        if cwd is None or not Path(cwd).is_absolute():  # a relative one would be read from moshpit's own folder
            return False
        real = Path(cwd).resolve()
    except (SessionReadError, OSError, RuntimeError, ValueError):
        return False
    return any(real.is_relative_to(f) for f in folders)


def _pick(flow: "FlowService", pid: str, ids: list[str]) -> tuple[dict, list[Picked]]:
    """Every id checked before anything starts: it is listed, and its session ran in this project."""
    with flow.conn() as c:
        p = flow.project(c, pid)
        listed = {s.id: s for s in listed_sessions(c, p)}
    if unknown := [i for i in ids if i not in listed]:
        raise GateError(404, "SESSION_NOT_FOUND", f"{len(unknown)} of the picked sessions are not in the list")
    repo = Path(p["repo_path"])
    folders = [Path(f).resolve() for f in repo_cwds(repo)]
    out = []
    for sid in ids:
        files = session_files(repo, transcript.projects_root(), sid)
        path = next((f for f in files if _ran_in(f, folders)), None)
        if path is None:
            raise GateError(422, "SESSION_OTHER_PROJECT", f"session {sid} did not run in a folder of this project")
        s = listed[sid]
        title = s.title or f"Claude Code session of {(s.started or 'an unknown day')[:10]}"
        out.append(Picked(sid, path, title, s.branch or "unknown"))
    return p, out


def progress(flow: "FlowService", pid: str) -> list[dict]:
    """The sessions of the last import of the project, in the order picked."""
    return [i.view() for i in flow.imports.get(pid, [])]


async def start(flow: "FlowService", pid: str, ids: list[str]) -> list[dict]:
    """Check the picked ids and import them one after another in the background."""
    ids = list(dict.fromkeys(ids))
    if pid in flow.importing:
        raise GateError(409, "IMPORT_RUNNING", "an import of this project is still running")
    flow.importing.add(pid)  # no await since the check
    try:
        project, items = await asyncio.to_thread(_pick, flow, pid, ids)
        with flow.conn() as c:
            try:
                flow.pick_agent(c, pid, "analyst")
            except GateError as e:
                if e.code != "AGENT_BUSY":
                    raise
                raise GateError(409, "ANALYST_BUSY", BUSY) from None
    except BaseException:
        flow.importing.discard(pid)
        raise
    flow.imports[pid] = items
    flow._spawn(_run(flow, project, items), name=f"session import {pid}")
    return progress(flow, pid)


async def _run(flow: "FlowService", project: dict, items: list[Picked]) -> None:
    pid = project["id"]
    kills = flow.get_mgr().kills
    halted: str | None = None  # why no further session is started
    try:
        for item in items:
            if halted or flow.get_mgr().kills != kills:
                _fail(flow, pid, item, halted or STOPPED)
                continue
            try:
                halted = await _one(flow, project, item)
            except Exception as e:  # noqa: BLE001 - the text of an error can quote the session: only its type is kept
                log.error("the import of session %s failed: %s", item.id, type(e).__name__)
                _fail(flow, pid, item, FAILED)
    finally:
        flow.importing.discard(pid)


def _fail(flow: "FlowService", pid: str, item: Picked, reason: str) -> None:
    item.state, item.reason = "failed", reason
    with flow.conn() as c:
        audit.record(c, pid, "session import failed", "session", item.id, {"reason": reason},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    publish(flow.bus, pid, "discovery", event="import", id=item.id, status="failed")


async def _one(flow: "FlowService", project: dict, item: Picked) -> str | None:
    """Import one session. The answer is why the sessions after it must not start, or None."""
    pid, mgr = project["id"], flow.get_mgr()
    try:
        text = await asyncio.to_thread(session_text, item.path)
    except SessionStageError:
        _fail(flow, pid, item, NO_TEXT)
        return None
    except SessionReadError:
        _fail(flow, pid, item, UNREADABLE)
        return None
    prompt = PROMPT.format(name=project["name"], branch=item.branch, untrusted=sources.UNTRUSTED, text=text)
    try:
        with flow.conn() as c:
            agent = flow.pick_agent(c, pid, "analyst")
        run_id = (await mgr.start_phase_run(pid, agent, prompt, actor_id=flow.actor, done_only=True))["id"]
    except (GateError, RunError) as e:
        reason = BUSY if e.code == "AGENT_BUSY" else NOT_STARTED
        _fail(flow, pid, item, reason)
        return reason
    item.state = "running"
    publish(flow.bus, pid, "discovery", event="import", id=item.id, status="running")
    while mgr.pending(pid, run_id):
        await asyncio.sleep(flow.poll_s)
    with flow.conn() as c:
        row = c.execute("SELECT status FROM run WHERE project_id = ? AND id = ?", (pid, run_id)).fetchone()
        done = c.execute("SELECT payload FROM run_event WHERE project_id = ? AND run_id = ? AND kind = 'system'"
                         " AND json_extract(payload, '$.event') = 'done'", (pid, run_id)).fetchone()
        failed = c.execute("SELECT 1 FROM run_event WHERE project_id = ? AND run_id = ? AND kind = 'turn_end'"
                           " AND json_extract(payload, '$.is_error')", (pid, run_id)).fetchone()
    if row is None or row["status"] == "interrupted":  # a person stopped it, or it left the queue
        _fail(flow, pid, item, STOPPED)
        return STOPPED
    report = json.loads(done["payload"]) if done else {}
    note = scrub_paths(str(report.get("summary") or ""))
    if report.get("refused"):  # the run manager did not store a note with a key
        _fail(flow, pid, item, HOLDS_KEY)
    elif not note.strip():
        _fail(flow, pid, item, TURN_FAILED if failed else NO_NOTE)
    elif secret_line(f"{item.title}\n{note}"):  # the note is committed: the push check would stop on it, or worse
        _fail(flow, pid, item, HOLDS_KEY)
    else:
        saved = await asyncio.to_thread(sources.save_session_note, project, item.id, item.title, note,
                                        added_by=flow.actor)
        with flow.conn() as c:
            audit.record(c, pid, "imported session", "source", saved["id"], {"session": item.id},
                         actor_id=flow.actor)
            c.commit()
        item.state, item.source = "done", saved["id"]
        publish(flow.bus, pid, "discovery", event="import", id=item.id, status="done")
    return None
