"""The change list of a chat card: what the lead asks to change in the roadmap and the brief. moshpit checks every id
against the database and makes the card's lines from its own data, so a card cannot show another thing than what is
there. The same check runs again when an accepted
card is applied."""

import difflib
import json
import re
import sqlite3
from pathlib import Path
from typing import NoReturn

from moshpit.flow import discovery, plan
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths
from moshpit.safe_read import ReadError

MAX_CHANGES = 30
LANES = ("now", "next", "later")
MAX_TITLE = 200
MAX_WHAT = 500
MAX_LINES = 2000  # of a section, old or new: the comparison of more can take seconds
FIELDS = {"new": {"milestone", "title", "what", "after"}, "changed": {"item", "what"},
          "moved": {"item", "milestone", "place"}, "cut": {"item"}}
OPTIONAL = {"new": {"after"}, "moved": {"milestone"}}
RUNNING = ("building", "review")


def _bad(message: str) -> NoReturn:
    raise GateError(422, "BAD_CHANGE", message)


def _text(change: dict, key: str, limit: int) -> str:
    value = change[key]
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _bad(f"{change['kind']}: {key} must be a text of 1 to {limit} characters")
    return scrub_paths(value.strip())


def _shape(change: object) -> dict:
    """One change with exactly the fields of its kind, the texts cleaned. Ids are checked against the roadmap later."""
    if not isinstance(change, dict) or change.get("kind") not in tuple(FIELDS):
        _bad(f"each change is an object with a kind: {', '.join(FIELDS)}")
    kind = change["kind"]
    given, fields = set(change) - {"kind"}, FIELDS[kind]
    if given - fields or fields - OPTIONAL.get(kind, set()) - given:
        _bad(f"{kind} takes {', '.join(sorted(fields))}")
    out = dict(change)
    for key in {"item", "milestone"} & given:
        if not isinstance(change[key], str):
            _bad(f"{kind}: {key} must be an id")
    if "title" in fields:
        out["title"] = " ".join(_text(change, "title", MAX_TITLE).split())
    if "what" in fields:
        out["what"] = _text(change, "what", MAX_WHAT)
    if kind == "new":
        out["after"] = change.get("after", [])
        if not isinstance(out["after"], list) or not all(isinstance(x, str) for x in out["after"]):
            _bad("new: after must be a list of item ids")
    if kind == "moved" and type(change["place"]) is not int:
        _bad("moved: place must be a number, 1 for the first")
    return out


def _count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


def _cut_note(states: list[str]) -> str:
    done = states.count("done")
    open_ = len(states) - done - states.count("cancelled")
    if not done and "stuck" not in states:
        return "no work was started"
    parts = [f"{_count(open_, 'open task')} {'is' if open_ == 1 else 'are'} cancelled"] if open_ else []
    if done:
        parts.append(f"{_count(done, 'done task')} {'stays' if done == 1 else 'stay'} in the code")
    return ", ".join(parts)


def _faults(ms: list[dict], kept: set[str]) -> dict[tuple, str]:
    """Every single reason why a plan with these waits and files would be refused or would never run, so that a fault
    that is there already can be told from a new one."""
    out: dict[tuple, str] = {}
    for iid in sorted(plan.waits_in_a_loop(ms)):  # an item its own milestone waits for is one of these
        out["loop", iid] = f"{iid} would wait for itself"
    for a, _, b, _, paths in plan.file_clashes(ms, kept):
        out["files", frozenset((a, b)), tuple(paths)] = (f"{a} and {b} would both own {', '.join(paths)} with neither "
                                                         "waiting for the other")
    return out


def _as_plan(conn: sqlite3.Connection, pid: str, road: list[dict], order: dict[str, list[str]],
             cut: set[str], changed: set[str]) -> list[dict]:
    """The roadmap with its items where `order` puts them, shaped as a plan. A changed item has no tasks here: the
    planner writes them anew."""
    after = {i["id"]: i["after"] for m in road for i in m["items"]}
    tasks: dict[str, list[dict]] = {}
    for t in conn.execute("SELECT item_id, title, owns, status FROM task WHERE project_id = ? AND status != 'cancelled'"
                          " ORDER BY rowid", (pid,)):
        tasks.setdefault(t["item_id"], []).append({"title": t["title"], "status": t["status"], "owns": json.loads(t["owns"] or "[]")})
    return [{"id": m["id"], "after": m["after"],
             "items": [{"id": i, "after": [x for x in after[i] if x not in cut],
                        "tasks": [] if i in changed else tasks.get(i, [])} for i in order[m["id"]]]} for m in road]


def _roadmap(conn: sqlite3.Connection, pid: str, changes: list[dict]) -> dict:
    """The card's lines by milestone, what stays untouched, and the work that goes on."""
    road = plan.get_roadmap(conn, pid)["milestones"]
    names = {m["id"]: m["name"] for m in road}
    items = {i["id"]: (m["id"], i) for m in road for i in m["items"]}
    closed = {m["id"] for m in road
              if m["items"] and all(plan.item_done(conn, pid, i["id"]) for i in m["items"])}
    later = {m["id"] for m in road if "goal" in m and not m["items"]}  # kept for later: no plan write may fill it
    order = {m["id"]: [i["id"] for i in m["items"]] for m in road}  # as the roadmap will stand, step by step
    lines: dict[str, list[dict]] = {m: [] for m in order}
    named: set[str] = set()
    cut: set[str] = set()
    changed: set[str] = set()
    moves: list[tuple[dict, str, str, int]] = []  # line, item, its milestone and place before

    def open_milestone(mid: str) -> str:
        if mid not in order:
            _bad(f"there is no milestone {mid}")
        if mid in closed:
            raise GateError(409, "MILESTONE_CLOSED", f"milestone {mid} is finished: no card changes it")
        if mid in later:
            raise GateError(409, "MILESTONE_KEPT", f"{mid} is kept for later: a card puts nothing into it")
        return mid

    # cuts first, then moves in the order given: the places of the moves count in what is left
    for c in sorted(changes, key=lambda c: ("cut", "changed", "moved", "new").index(c["kind"])):
        kind = c["kind"]
        if kind == "new":
            mid = open_milestone(c["milestone"])
            if unknown := [x for x in c["after"] if x not in items or x in cut]:
                _bad(f"new: after names {', '.join(unknown)}, which is not an item that stays")
            lines[mid].append({"kind": kind, "item": None, "title": c["title"], "note": c["what"], "after": c["after"]})
            continue
        iid = c["item"]
        if iid not in items:
            _bad(f"there is no item {iid}")
        if iid in named:
            _bad(f"{iid} is named twice")
        named.add(iid)
        old, item = items[iid]
        open_milestone(old)
        states = [t["status"] for t in item["tasks"]]
        if kind != "moved" and any(s in RUNNING for s in states):
            raise GateError(409, "TASK_ACTIVE", f"item {iid} has work being built or reviewed: it cannot be changed or "
                            "cut now")
        mid = old
        if kind == "cut":
            if plan.item_done(conn, pid, iid):
                raise GateError(409, "ITEM_DONE", f"item {iid} is done: it cannot be cut")
            order[old].remove(iid)
            cut.add(iid)
            note = _cut_note(states)
        elif kind == "changed":
            changed.add(iid)
            note = c["what"]
        else:
            mid = open_milestone(c.get("milestone", old))
            was = [i["id"] for i in next(m for m in road if m["id"] == old)["items"]].index(iid) + 1
            now = order[old].index(iid) + 1
            order[old].remove(iid)
            if not 1 <= c["place"] <= len(order[mid]) + 1:
                _bad(f"moved: milestone {mid} has places 1 to {len(order[mid]) + 1}")
            if mid == old and c["place"] == now:
                _bad(f"moved: {iid} is at place {now} already")
            order[mid].insert(c["place"] - 1, iid)
            note = ""  # written below: a later move may shift this one
        lines[mid].append({"kind": kind, "item": iid, "title": item["title"], "note": note})
        if kind == "moved":
            moves.append((lines[mid][-1], iid, old, was))

    for m in road:
        if gone := [x for x in m["after"] if x in cut]:
            _bad(f"milestone {m['id']} waits for {', '.join(gone)}, and a card cannot change that: keep "
                 f"{', '.join(gone)}")
        for i in m["items"]:
            if i["id"] not in cut | changed and (gone := [x for x in i["after"] if x in cut]):
                _bad(f"{i['id']} waits for {', '.join(gone)}: cut or change it too")
    total = len(items) - len(cut) + sum(c["kind"] == "new" for c in changes)
    open_ = total - sum(mid in closed for mid, _ in items.values())  # finished milestones do not count
    if changes and (not total or open_ > plan.MAX_ITEMS):
        _bad(f"the roadmap needs 1 to {plan.MAX_ITEMS} items (finished milestones do not count)")

    if moves:
        start = {m["id"]: [i["id"] for i in m["items"]] for m in road}
        if order == {mid: [i for i in ids if i not in cut] for mid, ids in start.items()}:
            _bad("moved: the moves leave every item where it is")
        for line, iid, old, was in moves:
            mid = next(m for m, ids in order.items() if iid in ids)
            place = order[mid].index(iid) + 1
            line["note"] = (f"from {old} to {mid}, place {place}" if mid != old else
                            f"from place {was} to place {place}" if place != was else f"place {place}")
        kept = {i for i, (mid, _) in items.items() if mid in closed}  # as a plan write sees finished milestones
        had = _faults(_as_plan(conn, pid, road, start, set(), changed), kept)
        if new := [why for key, why in _faults(_as_plan(conn, pid, road, order, cut, changed), kept).items() if key not in had]:
            _bad(f"after these moves: {'; '.join(new[:3])}")

    rank = {"new": 0, "changed": 1, "moved": 2, "cut": 3}
    unfinished = [m["id"] for m in road if m["id"] not in closed | later]  # as the roadmap page: now, next, later
    shown = [{"id": mid, "name": names[mid], "lane": LANES[min(unfinished.index(mid), len(LANES) - 1)],
              "lines": sorted(ls, key=lambda ln: rank[ln["kind"]])} for mid, ls in lines.items() if ls]
    touched = {m["id"] for m in shown} | {items[i][0] for i in named}
    running = [t["id"] for _, item in items.values() for t in item["tasks"] if t["status"] in RUNNING]
    return {"milestones": shown, "running": running,
            "untouched": {"milestones": len(road) - len(touched), "items": len(items) - len(named)}}


def _lines(text: str) -> list[str]:
    return [ln.rstrip() for ln in text.splitlines() if ln.strip()]


def _line_diff(a: list[str], b: list[str]) -> list[dict]:
    """The lines that go and come. Whole lines only: a comparison of characters takes minutes on a long list."""
    out: list[dict] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if tag != "equal":
            out += [{"kind": "out", "text": ln} for ln in a[i1:i2]] + [{"kind": "new", "text": ln} for ln in b[j1:j2]]
    return out


def brief_part(project: dict, brief: dict) -> list[dict]:
    """The new section texts next to the signed ones, with the lines that go and come. It reads files only, so a
    caller can do it before it locks the database."""
    out, repo = [], Path(project["repo_path"])
    for section, text in brief.items():
        if section not in discovery.DOC_OF:
            _bad(f"there is no section {section}; use one of {', '.join(discovery.DOC_OF)}")
        if not isinstance(text, str) or not text.strip() or len(text) > discovery.MAX_SECTION_CHARS:
            _bad(f"{section}: give a text of 1 to {discovery.MAX_SECTION_CHARS} characters")
        doc = discovery.DOC_OF[section]
        try:
            was = discovery.read_sections(repo, doc).get(section, "")
        except (OSError, ReadError):
            raise GateError(422, "DISCOVERY_FILE_UNREADABLE", f"{doc}.md cannot be read") from None
        new = "\n".join(scrub_paths(text.strip()).splitlines())
        headings = {title for title, _ in discovery.DOCS[doc].values()}
        for ln in new.splitlines():  # read_sections would take the rest as that section's text
            m = re.match(r"^## (.+?)\s*$", ln)
            if m and m.group(1) in headings:
                _bad(f"{section}: the text must not hold the line '## {m.group(1)}', the heading of a section")
        a, b = _lines(was), _lines(new)
        if max(len(a), len(b)) > MAX_LINES:
            _bad(f"{section}: a card compares at most {MAX_LINES} lines; the old or the new text has more")
        lines = _line_diff(a, b)
        if not lines:
            _bad(f"{section}: the text does not change")
        out.append({"section": section, "title": discovery.DOCS[doc][section][0], "was": was, "text": new,
                    "lines": lines})
    return out


def card(conn: sqlite3.Connection, project: dict, changes: object, brief: object,
         compared: list[dict] | None = None) -> dict:
    """Check a change list and new brief texts and turn them into the content of a card. `compared` is
    `brief_part` of the same brief, made already."""
    if not isinstance(changes, list) or not isinstance(brief, dict) or not (changes or brief):
        _bad("give a list of changes, new brief texts ({section: text}), or both")
    if len(changes) > MAX_CHANGES:
        _bad(f"a card holds at most {MAX_CHANGES} changes; put the rest in a later one")
    checked = [_shape(c) for c in changes]
    return {"changes": checked, **_roadmap(conn, project["id"], checked), "brief": brief_part(project, brief) if compared is None else compared}
