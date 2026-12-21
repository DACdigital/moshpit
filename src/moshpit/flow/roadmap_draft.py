"""The architect's structured roadmap draft: validate it, store it, read it back.

The draft is agent text. It is checked here against a closed format (known keys, caps, ids) before it is stored, and
checked again when it is read, because the file sits in a folder an agent can write. Text is kept as typed: nothing
is interpreted, so a reader must show it as text.

Format: {"phases": [phase, ...]}, 1 to 8 phases, at most 40 items in all, at most 24 KB stored.
  phase: id, name (60), exit_check (300, required), goal (300), after [ids], items [item, ...] (12)
  item:  id, title (80), size S|M|L, exit_check (300), after [ids] (6), epics [ids] (6)
An id is 1 to 20 of A-Z a-z 0-9 . _ - and is unique in the whole draft. `after` names a phase or an item that is
listed EARLIER in the draft, so a loop cannot be written: a loop is refused as "reorder" or as a wait for itself.
Text fields are one line: control characters (newline, NUL, escape), line separators and bidi marks are refused.

Nothing calls `write` yet: the tool that does comes in a later change."""

import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

import yaml

from moshpit import safe_yaml
from moshpit.safe_read import ReadError, read_bytes_under, write_bytes_under

log = logging.getLogger(__name__)

PARTS = (".moshpit", "discovery")
NAME = "roadmap-draft.yaml"  # fixed: the agent never chooses the path

MAX_BYTES = 24 * 1024
READ_CAP = MAX_BYTES + 2 * 1024  # a margin over what `write` can produce
MAX_PHASES, MAX_PHASE_ITEMS, MAX_ITEMS, MAX_REFS = 8, 12, 40, 6
SIZES = ("S", "M", "L")
ID_RE = re.compile(r"[A-Za-z0-9._-]{1,20}")  # always used with fullmatch: `$` would accept a trailing newline
MAX_PROBLEMS = 50
ID_RULE = "must be 1 to 20 letters, digits, '.', '_' or '-'"
ONE_LINE = "must be one line without control characters"

Problem = dict[str, str]


def _key(k: Any) -> str:
    """A short, ASCII-only form of agent text for a message. Cut BEFORE it is rendered: a key of 10 MB costs 42
    characters of work, not 10 MB. (Agent keys are text; only a text key can be long.)"""
    if not isinstance(k, str):
        return f"<{type(k).__name__}>"  # never render it: ascii(10**5000) raises ValueError
    return ascii(k[:42])[:42]


class _Check:
    def __init__(self) -> None:
        self.problems: list[Problem] = []
        self.seen: set[str] = set()  # ids listed so far, in document order
        self.later: set[str] = set()  # every id of the draft, to tell "later" from "unknown"

    def bad(self, path: str, message: str) -> None:
        if len(self.problems) > MAX_PROBLEMS:
            return
        if len(self.problems) == MAX_PROBLEMS:
            path, message = "draft", "too many problems: fix these first"
        self.problems.append({"path": path, "message": message})

    def obj(self, v: Any, path: str, allowed: tuple[str, ...]) -> dict | None:
        if not isinstance(v, dict):
            self.bad(path, "must be an object")
            return None
        for k in v:
            if k not in allowed:
                self.bad(path, f"unknown key {_key(k)}")
        return v

    def text(self, o: dict, k: str, path: str, cap: int, *, required: bool) -> str:
        p = f"{path}.{k}"
        if k not in o:
            if required:
                self.bad(p, "is required")
            return ""
        v = o[k]
        if not isinstance(v, str):
            self.bad(p, "must be text")
        elif len(v) > cap:  # before the character scan: a huge string is never scanned
            self.bad(p, f"is over {cap} characters")
        elif any(unicodedata.category(c).startswith("C") or unicodedata.category(c) in ("Zl", "Zp") for c in v):
            self.bad(p, ONE_LINE)
        elif required and not v.strip():
            self.bad(p, "must not be empty")
        else:
            return v
        return ""

    def new_id(self, o: dict, path: str) -> str:
        p = f"{path}.id"
        v = o.get("id")
        if "id" not in o:
            self.bad(p, "is required")
        elif not isinstance(v, str):
            self.bad(p, "must be text")
        elif not ID_RE.fullmatch(v):
            self.bad(p, ID_RULE)
        elif v in self.seen:
            self.bad(p, f"duplicate id {_key(v)}")
        else:
            self.seen.add(v)
            return v
        return ""

    def refs(self, o: dict, k: str, path: str, own: str, *, ids: bool, phase: str = "") -> list[str]:
        """`after` (ids that must be listed earlier) or `epics` (ids with no further rule). `phase` is the id of the
        phase an item sits in: the item may not wait for it (that is a loop through containment)."""
        if k not in o:
            return []
        p = f"{path}.{k}"
        v = o[k]
        if not isinstance(v, list):
            self.bad(p, "must be a list")
            return []
        if len(v) > MAX_REFS:
            self.bad(p, f"has more than {MAX_REFS} entries")
            return []
        out: list[str] = []
        for n, r in enumerate(v):
            rp = f"{p}[{n}]"
            if not isinstance(r, str):
                self.bad(rp, "must be text")
            elif not ID_RE.fullmatch(r):
                self.bad(rp, ID_RULE)
            elif r in out:
                self.bad(rp, f"{_key(r)} is listed twice")
            elif ids and own and r == own:
                self.bad(rp, f"{_key(r)} cannot wait for itself")
            elif ids and phase and r == phase:
                self.bad(rp, "an item cannot wait for its own phase")
            elif ids and r not in self.seen:
                if r in self.later:
                    self.bad(rp, f"{_key(r)} comes later: reorder so it is listed first")
                else:
                    self.bad(rp, f"no phase or item has the id {_key(r)}")
            else:
                out.append(r)
        return out


def _all_ids(raw: Any) -> set[str]:
    """Every well-formed id string in a phases list: only to tell an id that comes later from one that is unknown."""
    out: set[str] = set()
    if not isinstance(raw, list):
        return out
    for ph in raw[:MAX_PHASES]:
        if not isinstance(ph, dict):
            continue
        its = ph.get("items")
        for o in [ph, *(its[:MAX_PHASE_ITEMS] if isinstance(its, list) else [])]:
            if isinstance(o, dict) and isinstance(o.get("id"), str) and ID_RE.fullmatch(o["id"]):
                out.add(o["id"])
    return out


def validate(obj: Any) -> tuple[dict | None, list[Problem]]:
    """(draft, []) with every optional field filled in, or (None, problems). Each problem is {"path", "message"}.
    The input is not changed."""
    c = _Check()
    top = c.obj(obj, "draft", ("phases",))
    if top is None:
        return None, c.problems
    raw = top.get("phases")
    if "phases" not in top:
        c.bad("phases", "is required")
        return None, c.problems
    if not isinstance(raw, list):
        c.bad("phases", "must be a list")
        return None, c.problems
    if not 1 <= len(raw) <= MAX_PHASES:
        c.bad("phases", f"needs 1 to {MAX_PHASES} phases")
        return None, c.problems
    c.later = _all_ids(raw)
    total = sum(len(its) for p in raw if isinstance(p, dict) and isinstance(its := p.get("items"), list))
    if total > MAX_ITEMS:
        c.bad("phases", f"has more than {MAX_ITEMS} items in total")
    phases = []
    for n, ph in enumerate(raw):
        path = f"phases[{n}]"
        o = c.obj(ph, path, ("id", "name", "goal", "exit_check", "after", "items"))
        if o is None:
            continue
        pid = c.new_id(o, path)
        out: dict[str, Any] = {"id": pid, "name": c.text(o, "name", path, 60, required=True),
               "goal": c.text(o, "goal", path, 300, required=False),
               "exit_check": c.text(o, "exit_check", path, 300, required=True),
               "after": c.refs(o, "after", path, pid, ids=True), "items": []}
        raw_items = o.get("items", [])
        if not isinstance(raw_items, list):
            c.bad(f"{path}.items", "must be a list")
        elif len(raw_items) > MAX_PHASE_ITEMS:
            c.bad(f"{path}.items", f"has more than {MAX_PHASE_ITEMS} items")
        else:
            for m, it in enumerate(raw_items):
                ip = f"{path}.items[{m}]"
                io = c.obj(it, ip, ("id", "title", "size", "exit_check", "after", "epics"))
                if io is None:
                    continue
                iid = c.new_id(io, ip)
                size = io.get("size")
                if "size" not in io:
                    c.bad(f"{ip}.size", "is required")
                elif not isinstance(size, str) or size not in SIZES:
                    c.bad(f"{ip}.size", "must be S, M or L")
                out["items"].append({
                    "id": iid, "title": c.text(io, "title", ip, 80, required=True),
                    "size": size if isinstance(size, str) else "",
                    "exit_check": c.text(io, "exit_check", ip, 300, required=False),
                    "after": c.refs(io, "after", ip, iid, ids=True, phase=pid), "epics": c.refs(io, "epics", ip, "", ids=False)})
        phases.append(out)
    if c.problems:
        return None, c.problems
    draft = {"phases": phases}
    if len(_dump(draft)) > MAX_BYTES:
        return None, [{"path": "draft", "message": "is over 24 KB when stored"}]
    return draft, []


def _dump(draft: dict) -> bytes:
    return yaml.safe_dump(draft, sort_keys=False, allow_unicode=True, default_flow_style=False).encode()


def write(project: dict, obj: Any) -> list[Problem]:
    """Validate, then store at the fixed path. Returns the problems; when there are any, nothing was written and an
    earlier draft stays. A link in the folder chain raises ReadError (a ValueError); a write failure is the OSError."""
    draft, problems = validate(obj)
    if draft is None:
        return problems
    write_bytes_under(Path(project["repo_path"]), PARTS, NAME, _dump(draft))
    return []


def read(project: dict) -> dict | None:
    """The stored draft, or None for anything that is not a good draft: missing, a link, not a regular file, too
    big, not UTF-8, bad YAML, or content that fails `validate`. The file is checked again because an agent can edit it.

    Any failure gives None. The loader raises more than YAMLError (ValueError for `2020-02-30` or an int over
    4300 digits, KeyError for `!!bool maybe`, YamlRefused for deep nesting), and this runs on every page load, so the list of
    errors is not trusted to be complete."""
    try:
        data = read_bytes_under(Path(project["repo_path"]), PARTS, NAME, max_bytes=READ_CAP)
        draft, _ = validate(safe_yaml.load(data))
    except ReadError:
        return None  # missing, a link, not a regular file, too big: the normal ways to have no draft
    except Exception as e:  # agent-written file; any parse failure falls back
        log.warning("roadmap draft file ignored: %s", type(e).__name__)  # the type only: no content, no path
        return None
    return draft
