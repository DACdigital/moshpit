"""The prompt of every builder start, in one place.

The run manager builds it for a start with no prompt (the dispatcher, the assign button, a handoff to a fresh
session) and wraps the text of a start that has one (a send-back, a queued restart, a stalled restart, a manual start).
It names the task, gives its scenarios, and, when the task's newest review asked for changes, that review's findings.
Everything is read from the database when the run starts, so a start that waited in the queue, or survived a server
stop, gets the same text as one made at once.
"""

import json
import sqlite3

from moshpit.flow import built_text
from moshpit.privacy import scrub_paths

MAX_FINDINGS_CHARS = 8000
MAX_SCENARIOS_CHARS = 4000
MAX_SUMMARY_CHARS = 500
BACKGROUND = "Commands that you leave running in the background end with your run."


def merge_main(main: str) -> str:
    """The line of a later start. The local main: moshpit keeps it current, and agents never fetch."""
    return (f"Before you work: merge {main} into your branch, do not rebase: run `git merge {main}`, fix any "
            f"conflicts, then go on. Your branch may be behind {main}.")

_ORDER = {"blocking": 0, "should-fix": 1, "nit": 2, "advisory": 3}


def update_hint(main: str) -> str:
    """The line of a first build. A project's own copy of the rules may still say to rebase."""
    return (f"To bring your branch up to date, merge {main} into your branch, do not rebase: `git merge {main}`. "
            "This holds over an older rule that says otherwise.")


def _cut_lines(lines: list[str], limit: int) -> tuple[list[str], int]:
    """The lines that fit in `limit` characters, and how many were left out."""
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    return kept, len(lines) - len(kept)


def _scenarios(c: sqlite3.Connection, pid: str, item: str | None) -> str:
    if not item:
        return ""
    from moshpit.flow import acceptance
    s = acceptance.get_set(c, pid, item)
    if not s or s["status"] not in ("review", "approved") or not s["scenarios"] or not s["path"]:
        return ""
    title = c.execute("SELECT title FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, item)).fetchone()
    text = acceptance.render(item, title["title"] if title else item, s["scenarios"], s["uncovered"], s["note"])
    kept, left = _cut_lines(scrub_paths(text).splitlines(), MAX_SCENARIOS_CHARS)
    return f"Acceptance scenarios (file {s['path']}):\n\n" + "\n".join(kept) + ("\n(cut; read the file)" if left else "")


def _findings(c: sqlite3.Connection, pid: str, tid: str) -> tuple[bool, str]:
    """(a review exists, the findings section). The section comes from the newest review row only, and only when
    that review asked for changes: an approve after a changes review leaves no old findings behind."""
    row = c.execute("SELECT verdict, summary, findings FROM review WHERE project_id = ? AND task_id = ?"
                    " ORDER BY rowid DESC LIMIT 1", (pid, tid)).fetchone()
    if not row:
        return False, ""
    if row["verdict"] != "changes":
        return True, ""
    try:
        found = [f for f in json.loads(row["findings"]) if isinstance(f, dict)]
    except ValueError:
        found = []
    # The severest first; the sort keeps report order. An unknown severity sorts first (0), so a finding that
    # cannot be ranked is never cut before a known one.
    found.sort(key=lambda f: _ORDER.get(str(f.get("severity")), 0))
    lines = []
    for f in found:
        where = f"{f.get('file') or ''}{':' + str(f['line']) if f.get('line') else ''}"
        lines.append(scrub_paths(f"- [{f.get('severity')}] {where} {f.get('text') or ''}".replace("  ", " ")))
    kept, left = _cut_lines(lines, MAX_FINDINGS_CHARS)
    summary = scrub_paths(row["summary"] or "")[:MAX_SUMMARY_CHARS]
    head = f"Findings from the last review (it asked for changes; this start may not follow a new review): {summary}".rstrip()
    tail = [f"({left} more findings were cut: ask for them with the review tool or read the review)"] if left else []
    return True, "\n".join([head, *kept, *tail])


def kept_note(c: sqlite3.Connection, pid: str, tid: str, carried: str) -> str | None:
    """Why the task was sent back to its builder, unless the text of this start already says it."""
    row = c.execute("SELECT note FROM builder_note WHERE project_id = ? AND task_id = ?", (pid, tid)).fetchone()
    if not row or scrub_paths(row["note"]) in scrub_paths(carried):
        return None
    return scrub_paths(row["note"])


def builder_prompt(c: sqlite3.Connection, task: dict, note: str | None = None, decisions: str = "",
                   handoff: str | None = None, team_notes: str = "") -> str:
    """`note` is the reason of this start (a send-back, a restart, a manual text); `handoff` the note of an earlier
    session; `team_notes` the team findings block, read by the caller (it runs git). A task that is still ready gets
    no merge line and no review findings: it is a first build."""
    pid, tid = task["project_id"], task["id"]
    parts = [f"Task {tid}: {task['title']}", f"Branch: {task['branch']}", BACKGROUND]
    if task.get("description"):
        parts.append(task["description"])
    from moshpit.flow import acceptance
    if how := acceptance.writing_guide(c, task):
        parts.append(how)
    scenarios = _scenarios(c, pid, task.get("item_id"))
    if scenarios:
        parts.append(scenarios)
    project = c.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
    owns = task.get("owns") or []
    owns = json.loads(owns) if isinstance(owns, str) else owns
    if built := built_text.for_builder(c, project, None if acceptance.is_test_task(c, project, task) else owns):
        parts.append(built)
    reviewed, findings = _findings(c, pid, tid)
    if note:
        parts.append(scrub_paths(note))
    if kept := kept_note(c, pid, tid, note or ""):
        parts.append(kept)
    if findings:
        parts.append(findings)
    if team_notes:
        parts.append(team_notes)
    if decisions:
        parts.append(decisions)
    if handoff:
        parts.append("You continue earlier work of another session. Its handoff note:\n\n" + handoff)
    main = project["main_branch"]
    later = reviewed or handoff or task.get("status") != "ready"
    parts.append(merge_main(main) if later else update_hint(main))
    return "\n\n".join(parts)
