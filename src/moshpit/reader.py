"""The limits of the run that reads the code of an existing project, and of the ones that join and check what was read.

It reads text that anyone who ever committed to the project wrote. So it works in a copy of one commit
(flow/snapshot), never in the repository, and has three read tools and its report. No shell, web, edits, questions,
proposals or other MCP server, whatever the project's role or agent files say: the limits go by the role id, in code.
"""

import re
from typing import Any

ROLE = "reader"
REPORT_TOOL = "moshpit_reading_write"
READ_TOOLS = ("Read", "Grep", "Glob")
ONLY_TOOLS = (*READ_TOOLS, f"mcp__moshpit__{REPORT_TOOL}")  # the names the CLI calls them by
COPY_MESSAGE = "the reader works only in a copy of a commit that moshpit made; it is never started anywhere else."

MAX_SUMMARY = 1_000
MAX_LINES = 80
MAX_TEXT = 400
MAX_FILES = 10
MAX_PATH = 300
FORM = ('{"summary": "what this part of the code is, in a few sentences", "lines": [{"text": "one fact about the '
        'code", "files": ["path/in/the/copy.py"]}]}')
# The page that the areas are joined into, and the form of the runs that write it: join and check.
SECTIONS = ("What it is", "What works today", "Parts", "Run and test", "Weak spots", "Questions for you")
PAGE_FORM = ('{"lines": [{"section": "' + SECTIONS[0] + '", "text": "one line of the page", "replaces": "the id of '
             'the page line it replaces, or an empty text"}]}')
# an update after a merge: lines of the areas that changed
UPDATE_FORM = ('{"lines": [{"area": "an area named in your message", "text": "one fact about the code", "replaces": '
               '"the id of the line it replaces, or an empty text"}]}')


def _text(value: Any, name: str, limit: int) -> str:
    # one line of plain text: no line end, control or direction character
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError(f"{name} must be one line of plain text, 1 to {limit} characters")
    return value.strip()


def _only(value: Any, name: str, fields: tuple[str, ...]) -> dict:
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"{name} must hold exactly these fields: {', '.join(fields)}")
    return value


def _path(value: Any) -> str:
    path = _text(value, "a file", MAX_PATH)
    if any(p in ("", ".", "..") for p in path.split("/")):  # a path from the root has an empty first part
        raise ValueError("a file must be a path inside the copy, written from its top folder")
    return path


def area_name(name: str) -> str:
    """The name an area of the code is stored under: never a section of the page, as their lines would mix."""
    return f"{name} (folder)" if name in SECTIONS else name


def _replaces(value: Any) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"(L-[0-9]{1,9})?", value):
        raise ValueError("replaces must be the id of a page line, or an empty text")
    return value or None


def _lines(report: Any) -> list:
    lines = _only(report, "the report", ("lines",))["lines"]
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise ValueError(f"lines must be a list of at most {MAX_LINES}")
    return lines


def check_update(report: Any) -> list[dict]:
    """The lines of an update run, with nothing in them but their own fields. ValueError as check_page."""
    out = []
    for line in _lines(report):
        line = _only(line, "a line", ("area", "text", "replaces"))
        out.append({"area": _text(line["area"], "area", MAX_PATH), "text": _text(line["text"], "text", MAX_TEXT),
                    "replaces": _replaces(line["replaces"])})
    return out


def check_page(report: Any) -> list[dict]:
    """The lines of a join or check run, with nothing in them but their own fields. ValueError says what is wrong,
    never the value."""
    out = []
    for line in _lines(report):
        line = _only(line, "a line", ("section", "text", "replaces"))
        section = line["section"]
        if section not in SECTIONS:
            raise ValueError(f"section must be one of: {', '.join(SECTIONS)}")
        replaces = _replaces(line["replaces"])
        out.append({"section": section, "text": _text(line["text"], "text", MAX_TEXT), "replaces": replaces})
    return out


def check_report(report: Any) -> dict:
    """The report of a reader, with nothing in it but its own fields. ValueError says what is wrong, never the value."""
    report = _only(report, "the report", ("summary", "lines"))
    lines = report["lines"]
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise ValueError(f"lines must be a list of at most {MAX_LINES}")
    out = []
    for line in lines:
        line = _only(line, "a line", ("text", "files"))
        files = line["files"]
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
            raise ValueError(f"files must be a list of 1 to {MAX_FILES} paths")
        out.append({"text": _text(line["text"], "text", MAX_TEXT), "files": [_path(f) for f in files]})
    return {"summary": _text(report["summary"], "summary", MAX_SUMMARY), "lines": out}
