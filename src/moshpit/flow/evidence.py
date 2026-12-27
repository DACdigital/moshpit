"""What a builder says it ran, given on moshpit_done, and how it compares with the run log.

Only a missing report is refused. Everything else is a mark that the reviewer and the person see. The marks are worked
out from the log when somebody looks. moshpit does not check that a scenario tests the goal, and it does not see a file
changed by a shell command.
"""

import json
import sqlite3
from pathlib import PurePosixPath

MAX_SCENARIOS = 10
MAX_TEXT = {"title": 200, "command": 8000, "note": 500, "result": 40}
RESULTS = ("pass", "fail", "not_run")
TEXT_SUFFIXES = (".md", ".txt", ".rst")
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")  # text files that change what agents do
AGENT_FOLDERS = (".moshpit", ".claude")
DEPENDENCY_NAMES = ("requirements", "constraints")  # requirements*.txt, constraints*.txt, requirements/*.txt
BUILD_FILES = ("cmakelists.txt",)
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
EXAMPLE = ('{"scenarios": [{"title": "...", "command": "the command you ran, as typed", '
           '"result": "pass, fail or not_run", "note": "for not_run: why"}]}')


def report(raw: object) -> dict | None:
    """The builder's evidence in its stored form: {scenarios: [...]} or {no_runtime_change: why}. None: it holds
    neither a scenario nor a reason."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    if not isinstance(raw, dict):
        return None
    given = raw.get("scenarios")
    scenarios = []
    for item in given if isinstance(given, list) else []:
        if not isinstance(item, dict):
            continue
        entry = {key: _text(item.get(key))[:size] for key, size in MAX_TEXT.items()}
        if entry["title"].strip() or entry["command"].strip():
            scenarios.append(entry)
    if scenarios:
        return {"scenarios": scenarios[:MAX_SCENARIOS]}
    why = _text(raw.get("no_runtime_change")).strip()
    return {"no_runtime_change": why[:MAX_TEXT["note"]]} if why else None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def is_text(path: str) -> bool:
    """A document by its ending. Files that change what agents do are not, nor are dependency and build files."""
    p = PurePosixPath(path)
    if p.name in AGENT_FILES or any(part in AGENT_FOLDERS for part in p.parts):
        return False
    if p.suffix.lower() == ".txt" and (p.name.lower() in BUILD_FILES or "requirements" in p.parts[:-1]
                                       or p.name.lower().startswith(DEPENDENCY_NAMES)):
        return False
    return p.suffix.lower() in TEXT_SUFFIXES


def missing(said: dict | None, changed: list[str] | None) -> str | None:
    """Why the report is refused, else None. `changed`: the files of the task branch, None when they were not read."""
    if said is None:
        why = "no evidence."
    elif "no_runtime_change" in said and changed == []:
        why = "no_runtime_change, but the branch changes no file: commit your work first."
    elif "no_runtime_change" in said and not all(is_text(f) for f in changed or []):
        why = "no_runtime_change, but the branch changes more than text files."
    else:
        return None
    return (f"{why} Give evidence={EXAMPLE} with 2 or 3 scenarios, one of them an error or edge case. A scenario you "
            'could not run is result "not_run" with the reason in note. For a change to text files only, '
            'evidence={"no_runtime_change": "why"}.')


def task_log(conn: sqlite3.Connection, project_id: str, task_id: str) -> list[tuple[str, dict]]:
    """The tool calls and results of the task's builder runs, oldest first."""
    rows = conn.execute(
        "SELECT e.kind, e.payload FROM run_event e"
        " JOIN run r ON r.project_id = e.project_id AND r.id = e.run_id"
        " JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
        " WHERE r.project_id = ? AND r.task_id = ? AND a.role_id != 'reviewer'"
        " AND e.kind IN ('tool_call', 'tool_result') ORDER BY r.rowid, e.seq", (project_id, task_id))
    return [(r["kind"], json.loads(r["payload"])) for r in rows]


def _in_work_folder(path: str, root: str) -> str | None:
    """The path relative to the builder's folder, None for a file outside it."""
    if not PurePosixPath(path).is_absolute():
        return path
    prefix = root.rstrip("/") + "/"
    return path.removeprefix(prefix) if root and path.startswith(prefix) else None


def checked(events: list[tuple[str, dict]], said: dict, root: str) -> list[dict]:
    """Each scenario of the report with its `marks` and the logged `output` of its command."""
    results = {p.get("id"): p for kind, p in events if kind == "tool_result"}
    ran: dict[str, tuple[int, dict | None]] = {}  # command -> where it was run last, and the result
    changed = -1  # where a file that is not text was written last
    for at, (kind, p) in enumerate(events):
        if kind != "tool_call":
            continue
        given, result = p.get("input") or {}, results.get(p.get("id"))
        if p.get("name") == "Bash":
            ran[_text(given.get("command")).strip()] = (at, result)
        elif p.get("name") in WRITE_TOOLS and (result is None or result.get("ok") is not False):
            path = _in_work_folder(_text(given.get("file_path") or given.get("notebook_path")), root)
            if path and not is_text(path):
                changed = at
    return [_marked(s, ran, changed) for s in said.get("scenarios", [])]


def _marked(scenario: dict, ran: dict[str, tuple[int, dict | None]], changed: int) -> dict:
    if scenario["result"] == "not_run":
        return {**scenario, "output": "", "marks": [f"could not run: {scenario['note'].strip() or 'no reason given'}"]}
    marks = ["fails"] if scenario["result"] == "fail" else []
    if scenario["result"] not in RESULTS:
        marks.append(f"unclear result: {scenario['result'].strip() or 'none given'}")
    found = ran.get(scenario["command"].strip()) if scenario["command"].strip() else None
    if found is None:
        return {**scenario, "output": "", "marks": [*marks, "not found in the log"]}
    at, result = found
    output = _text(result.get("summary")) if result else ""
    if result is None:  # the run ended in the middle of the command
        marks.append("no result in the log")
    elif result.get("ok") is False:  # a command that ran and failed starts with its exit code; else it was refused
        marks.append("ended with an error" if output.startswith("Exit code") else "did not run")
    if changed > at:
        marks.append("ran before the last change")
    return {**scenario, "output": output, "marks": marks}
