"""Build: the planner's output. roadmap.yaml, specs, tasks, one spec gate per new task and one per changed spec."""

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import yaml

from moshpit import audit, db
from moshpit.flow import order, plan_scope
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import blob_at, clean_error, commit_paths, restoring, snapshot
from moshpit.privacy import scrub_data, scrub_paths
from moshpit.gates import approvals, tasks
from moshpit.gates.errors import GateError
from moshpit.worktree import WorktreeManager
from moshpit.safe_read import FileTooLarge, NotARegularFile, ReadError, read_text_safe, write_bytes_under

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,19}$")
CRITERIA_RE = re.compile(r"^\s*1[.)]\s+\S", re.M)
CRITERION_RE = re.compile(r"^\s*(\d+)[.)]\s+\S", re.M)
DEFAULT_ROLE = "backend-dev"
NOT_BUILDERS = ("lead", "planner", "analyst", "designer", "reviewer", "po-agent", "test-agent", "appraiser")
MAX_ITEMS = 100
NAME_MAX = 30  # a criterion's short name: a label of one box
ROADMAP_HEADER = "# Generated file: every write replaces roadmap.yaml in full; comments and hand edits are lost.\n"


def roadmap_text(doc: dict) -> str:
    """roadmap.yaml as text: the generated-file header over the scrubbed dump. PyYAML has no round-trip mode
    and no round-trip writer is a dependency, so a rewrite drops comments; the header says what the file is."""
    return ROADMAP_HEADER + yaml.safe_dump(scrub_data(doc), sort_keys=False)


def save_file(repo: Path, rel: str, text: str, code: str) -> None:
    """Replace one repo file. No link below the repo is followed. The error holds no path: a refused link is a 409,
    a failure of the disk or the system a 500."""
    *parts, name = rel.split("/")
    try:
        write_bytes_under(repo, parts, name, text.encode())
    except ReadError as e:
        raise refused(name, e, code) from None
    except OSError as e:
        raise GateError(500, code, f"{name} could not be written: {clean_error(e, repo)}") from None


def refused(name: str, e: ReadError, code: str) -> GateError:
    """The answer to a link, a wrong kind of entry or a missing permission. The ReadError text names only the failing
    part; the OSError it was made from is its context."""
    fix = ("Give moshpit read and write access to that" if isinstance(e.__context__, PermissionError)
           else "Make that a real file or folder, not a link")
    return GateError(409, code, f"{name} could not be written: {e}. {fix}, then try again.")


def criteria_numbers(spec: str) -> list[int]:
    """The numbers of the numbered acceptance criteria in a spec, in order."""
    return [int(m.group(1)) for m in CRITERION_RE.finditer(spec or "")]


def criteria_texts(spec: str) -> dict[int, str]:
    """Number -> text of each numbered acceptance criterion, with the indented lines that continue it."""
    out: dict[int, str] = {}
    current = None
    for line in (spec or "").splitlines():
        if m := re.match(r"\s*(\d+)[.)]\s+(\S.*)", line):
            current = int(m.group(1)) if int(m.group(1)) not in out else None
            if current is not None:
                out[current] = m.group(2).strip()
        elif current is not None and line[:1].isspace() and line.strip():
            out[current] += " " + line.strip()
        else:
            current = None
    return out


def _criteria_names(iid: str, spec: str, names) -> dict[int, str]:
    """The optional short names of an item's acceptance criteria, by criterion number."""
    if names is None:
        return {}
    if not isinstance(names, dict):
        raise GateError(422, "BAD_PLAN", f"criteria_names of {iid} must be an object from criterion number to name")
    known = {str(n): n for n in criteria_numbers(spec)}
    out = {}
    for key, name in names.items():
        if str(key) not in known:
            raise GateError(422, "BAD_PLAN", f"criteria_names of {iid} names criterion '{key}', which its spec does not have")
        short = " ".join(name.split()) if isinstance(name, str) else ""
        if not 0 < len(short) <= NAME_MAX:
            raise GateError(422, "BAD_PLAN", f"the name of criterion {key} of {iid} must be 1 to {NAME_MAX} characters")
        out[known[str(key)]] = short
    return out


def _blank(covers) -> bool:
    """No covers given: missing, empty text or an empty list. (The number 0 is a value, and a wrong one.)"""
    return covers is None or covers == [] or (isinstance(covers, str) and not covers.strip())


def parse_covers(covers, limit: int | None = None) -> list[int]:
    """Criterion numbers from "1-3, 5", "Covers 2" or a list like [1, "4"]. With `limit` (the highest criterion
    number of the spec), a number or range above it is refused before the range is expanded."""
    parts = covers if isinstance(covers, list) else re.split(r"[,;]", str(covers).lower().replace("covers", " "))
    out: list[int] = []
    for part in parts:
        part = str(part).strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*(?:-|\.\.|to)\s*(\d+)", part) or re.fullmatch(r"(\d+)()", part)
        if not m:
            raise GateError(422, "BAD_PLAN", f"covers '{part}' is not a criterion number or a range (use '1-3, 5')")
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if lo < 1:
            raise GateError(422, "BAD_PLAN", f"covers '{part}': criteria are numbered from 1")
        if hi < lo:
            raise GateError(422, "BAD_PLAN", f"covers '{part}' is a range that runs backwards")
        if limit is not None and hi > limit:
            raise GateError(422, "COVER_UNKNOWN", f"covers '{part}' goes past the last criterion of the spec ({limit})")
        out.extend(range(lo, hi + 1))
    return out


def _task_covers(spec: str, item_tasks: list[dict]) -> dict[str, list[int]]:
    """Title -> criterion numbers of each task of a checked item. An only task with no covers has them all."""
    if len(item_tasks) == 1 and _blank(item_tasks[0].get("covers")):
        return {item_tasks[0]["title"].strip(): criteria_numbers(spec)}
    out: dict[str, set[int]] = {}  # two entries with one title are one task
    for t in item_tasks:
        out.setdefault(t["title"].strip(), set()).update([] if _blank(t.get("covers")) else parse_covers(t["covers"]))
    return {title: sorted(nums) for title, nums in out.items()}


def _check_cover(iid: str, spec: str, item_tasks: list[dict]) -> None:
    """Every numbered criterion of the spec is covered by exactly one task. A one-task item with no covers is
    covered by that task as a whole; with more tasks, the covers of all of them must add up."""
    if len(item_tasks) == 1 and _blank(item_tasks[0].get("covers")):
        return
    crit = criteria_numbers(spec)
    owner: dict[int, list[str]] = {}
    for t in item_tasks:
        covers = t.get("covers")
        try:
            nums = [] if _blank(covers) else parse_covers(covers, max(crit, default=0))
        except GateError as e:
            if e.code != "COVER_UNKNOWN":
                raise
            raise GateError(422, "COVER_UNKNOWN", f"item {iid}: {e.message}, but the spec has criteria "
                            f"{', '.join(map(str, crit))}") from None
        for n in dict.fromkeys(nums):
            owner.setdefault(n, []).append(str(t["title"]).strip())
    unknown = sorted(n for n in owner if n not in crit)
    if unknown:
        raise GateError(422, "COVER_UNKNOWN", f"item {iid}: covers names criterion {', '.join(map(str, unknown))}, but "
                        f"the spec has criteria {', '.join(map(str, crit))}")
    twice = sorted(n for n, who in owner.items() if len(who) > 1)
    if twice:
        raise GateError(422, "COVER_TWICE", f"item {iid}: criterion {', '.join(map(str, twice))} is covered twice (by "
                        + "; ".join(f"{n}: {' and '.join(owner[n])}" for n in twice) + "). Each criterion belongs to exactly one task")
    gaps = [n for n in crit if n not in owner]
    if gaps:
        raise GateError(422, "COVER_GAP", f"item {iid}: criterion {', '.join(map(str, gaps))} has no task. Every numbered "
                        "criterion must be in the covers of exactly one task (like covers: \"1-3\")")


def _check(plan: dict, roles: dict[str, str], kept: set[str], closed: set[str], stored: dict[str, set[str]]) -> None:
    """`kept` items are not written again, so only their ids and `after` are read. The limit counts the items of
    unfinished milestones. `stored` is what each item waits for now."""
    ms = plan.get("milestones")
    if not isinstance(ms, list) or not ms:
        raise GateError(422, "BAD_PLAN", "plan.milestones must be a non-empty list")
    seen_m, seen_i, n_items, n_open = set(), set(), 0, 0
    for m in ms:
        if not isinstance(m, dict) or not ID_RE.match(str(m.get("id", ""))) or not str(m.get("name", "")).strip():
            raise GateError(422, "BAD_PLAN", "each milestone needs an id (like M1) and a name")
        if m["id"] in seen_m:
            raise GateError(422, "BAD_PLAN", f"milestone id {m['id']} is used twice")
        seen_m.add(m["id"])
        for it in m.get("items") or []:
            n_items += 1
            n_open += m["id"] not in closed
            iid = str(it.get("id", ""))
            if not ID_RE.match(iid) or not str(it.get("title", "")).strip():
                raise GateError(422, "BAD_PLAN", f"each item needs an id (like R-1) and a title (milestone {m['id']})")
            if iid in seen_i:
                raise GateError(422, "BAD_PLAN", f"item id {iid} is used twice")
            seen_i.add(iid)
            if iid in kept:
                continue
            if not CRITERIA_RE.search(str(it.get("spec", ""))):
                raise GateError(422, "SPEC_NEEDS_CRITERIA", f"the spec of {iid} needs a numbered list of testable "
                                "acceptance criteria (1. ..., 2. ...)")
            if not it.get("tasks"):
                raise GateError(422, "BAD_PLAN", f"item {iid} needs at least one task")
            _check_cover(iid, str(it["spec"]), it["tasks"])
            it["criteria_names"] = _criteria_names(iid, str(it["spec"]), it.get("criteria_names"))
            for t in it["tasks"]:
                role = t.get("role") or DEFAULT_ROLE
                if not str(t.get("title", "")).strip():
                    raise GateError(422, "BAD_PLAN", f"a task of {iid} has no title")
                if role not in roles or role in NOT_BUILDERS:
                    raise GateError(422, "UNKNOWN_ROLE", f"task '{t.get('title')}': role '{role}' is not a builder role "
                                    f"of this project (use one of {sorted(r for r in roles if r not in NOT_BUILDERS)})")
                owns = t.get("owns")
                if not isinstance(owns, list) or not owns or not all(isinstance(x, str) and x.strip() for x in owns):
                    raise GateError(422, "BAD_PLAN", f"task '{t.get('title')}' of {iid}: owns must list the files or "
                                    "folders the task creates or changes (like [app/store.py, tests/test_store.py])")
                t["owns"] = tasks.clean_owns(owns)  # the one cleaning rule of the task API: two spellings of a path are one path
    if not n_items or n_open > MAX_ITEMS:
        raise GateError(422, "BAD_PLAN", f"the plan needs 1 to {MAX_ITEMS} items "
                        "(finished milestones do not count)")
    for m in ms:
        own = {str(it.get("id")) for it in m.get("items") or []}
        _check_after(m.get("after"), seen_i, own, f"milestone {m['id']}")
        for it in m.get("items") or []:
            _check_after(it.get("after"), seen_i, {str(it["id"])}, f"item {it['id']}")
    direct = _direct_waits(ms)  # a loop stored already, among kept items only, must not block every later plan
    _refuse_loop(direct, [(i, x) for i, waits in direct.items() for x in sorted(waits)
                          if i not in kept or x not in stored.get(i, ())])
    _check_owners(ms, kept)


def waits_in_a_loop(ms: list[dict]) -> set[str]:
    """Items that wait for themselves through other items: none of them would ever start."""
    return {iid for iid, seen in _waits_for(ms).items() if iid in seen}


def _norm(path: str) -> str:
    return path.strip().strip("/").removeprefix("./")


def overlaps(a: list[str], b: list[str]) -> list[str]:
    """Paths two tasks both own: the same file, or one inside a folder the other owns."""
    out = []
    for x in map(_norm, a):
        for y in map(_norm, b):
            if x == y or y.startswith(x + "/") or x.startswith(y + "/"):
                out.append(min(x, y, key=len))
    return sorted(set(out))


def _direct_waits(ms: list[dict]) -> dict[str, set[str]]:
    """Item -> the items its own and its milestone's after name."""
    return {str(it["id"]): set(it.get("after") or []) | set(m.get("after") or [])
            for m in ms for it in m.get("items") or []}


def _refuse_loop(direct: dict[str, set[str]], links: list[tuple[str, str]]) -> None:
    """Refuse when one of the `links` (item, item it waits for) is part of a loop: nothing in a loop can start."""
    for item, first in links:
        came_from, todo = {first: item}, [first]
        for x in todo:  # breadth first, so the message shows a shortest loop
            for y in sorted(direct.get(x, ())):
                if y not in came_from:
                    came_from[y] = x
                    todo.append(y)
        if item in came_from:
            path = [item]
            x = came_from[item]
            while x != item:
                path.append(x)
                x = came_from[x]
            path = [item, *reversed(path[1:]), item]
            raise GateError(422, "AFTER_LOOP", f"after would make a loop: {path[0]} waits for "
                            f"{', which waits for '.join(path[1:])}. None of them could ever start: remove one of these links")


def _stored_waits(conn: sqlite3.Connection, pid: str) -> dict[str, set[str]]:
    return _direct_waits([
        {"after": json.loads(m["after_items"] or "[]"), "items": [
            {"id": i["id"], "after": json.loads(i["after_items"] or "[]")} for i in conn.execute(
                "SELECT id, after_items FROM roadmap_item WHERE project_id = ? AND milestone_id = ?", (pid, m["id"]))]}
        for m in conn.execute("SELECT id, after_items FROM milestone WHERE project_id = ?", (pid,)).fetchall()])


def _waits_for(ms: list[dict]) -> dict[str, set[str]]:
    """Item -> every item it waits for, through its own and its milestone's after, followed to the end."""
    direct = _direct_waits(ms)
    out = {}
    for i in direct:
        seen, todo = set(), list(direct[i])
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                todo.extend(direct.get(x, ()))
        out[i] = seen
    return out


def file_clashes(ms: list[dict], kept: set[str] | frozenset[str] = frozenset()
                 ) -> Iterator[tuple[str, dict, str, dict, list[str]]]:
    """(item, task, item, task, paths) for every two tasks of different items that own the same files while neither
    item waits for the other. Tasks of one item that share files run in plan order (moshpit holds the later ones).
    Of a kept item only the open tasks count, and two kept items are not compared: the plan changes neither."""
    waits = _waits_for(ms)
    tasks_ = [(str(it["id"]), t) for m in ms for it in m.get("items") or [] for t in it["tasks"]
              if str(it["id"]) not in kept or t["status"] not in ("done", "cancelled")]
    for n, (ia, ta) in enumerate(tasks_):
        for ib, tb in tasks_[n + 1:]:
            if ia == ib or ia in waits[ib] or ib in waits[ia] or (ia in kept and ib in kept):
                continue
            both = overlaps(ta.get("owns") or [], tb.get("owns") or [])
            if both:
                yield ia, ta, ib, tb, both


def _check_owners(ms: list[dict], kept: set[str] | frozenset[str] = frozenset()) -> None:
    """Tasks of different items that own the same files must be ordered with after."""
    for ia, ta, ib, tb, both in file_clashes(ms, kept):
        raise GateError(422, "OWNERS_CLASH", f"tasks '{ta['title']}' ({ia}) and '{tb['title']}' ({ib}) both own "
                        f"{', '.join(both)}, and neither item waits for the other. Give one task the files, or "
                        f"add after: [{ia}] to {ib} (foundation first)")


def _check_after(after, items: set[str], own: set[str], where: str) -> None:
    """`after` lists item ids that must be done first (a review gate before the next milestones)."""
    if after is None:
        return
    if not isinstance(after, list) or not all(isinstance(x, str) for x in after):
        raise GateError(422, "BAD_PLAN", f"{where}: after must be a list of item ids")
    for x in after:
        if x not in items:
            raise GateError(422, "BAD_PLAN", f"{where}: after names {x}, which is not an item of the plan")
        if x in own:
            raise GateError(422, "BAD_PLAN", f"{where}: after cannot name its own item {x}")


def _check_drops(conn: sqlite3.Connection, pid: str, plan: dict) -> None:
    """The plan replaces the whole roadmap. A plan that leaves out existing items (a planner that sent only
    the items it changed) would delete them. Every existing item must be in the plan or listed in plan.remove."""
    remove = plan.get("remove") or []
    if not isinstance(remove, list) or not all(isinstance(x, str) for x in remove):
        raise GateError(422, "BAD_PLAN", "plan.remove must be a list of item ids")
    kept = {str(it.get("id")) for m in plan["milestones"] for it in m.get("items") or []}
    existing = [r["id"] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? ORDER BY rowid", (pid,))]
    unknown = [x for x in remove if x not in existing]
    if unknown:
        raise GateError(422, "BAD_PLAN", f"plan.remove names {', '.join(unknown)}, which are not items of the roadmap")
    both = [x for x in remove if x in kept]
    if both:
        raise GateError(422, "BAD_PLAN", f"{', '.join(both)} are both in the plan and in plan.remove")
    dropped = [x for x in existing if x not in kept and x not in remove]
    if dropped:
        raise GateError(422, "PLAN_DROPS_ITEMS", f"the plan leaves out {len(dropped)} existing item(s): "
                        f"{', '.join(dropped)}. The plan replaces the whole roadmap: send every item, changed or not. "
                        "To delete an item on purpose, list its id in plan.remove")


def _check_replaces(conn: sqlite3.Connection, pid: str, plan: dict) -> list[tuple[str, str]]:
    """(old task, new item) pairs from the replaces of the new tasks. A replaced task must exist, be open and not run."""
    out = []
    for m in plan["milestones"]:
        for it in m.get("items") or []:
            for t in it["tasks"]:
                rep = t.get("replaces") or []
                if isinstance(rep, str):
                    rep = [x.strip() for x in rep.split(",") if x.strip()]
                if not isinstance(rep, list) or not all(isinstance(x, str) for x in rep):
                    raise GateError(422, "BAD_PLAN", f"task '{t.get('title')}': replaces must be a list of task ids")
                for tid in rep:
                    row = conn.execute("SELECT status, item_id, title FROM task WHERE project_id = ? AND id = ?",
                                       (pid, tid)).fetchone()
                    if not row:
                        raise GateError(422, "REPLACES_UNKNOWN", f"task '{t.get('title')}' replaces {tid}, which is not "
                                        "a task of this project")
                    if row["status"] in ("building", "review"):
                        raise GateError(409, "TASK_ACTIVE", f"task '{t.get('title')}' replaces {tid}, which is "
                                        f"{row['status']}; ask the lead to stop it first")
                    if row["status"] in ("done", "cancelled"):
                        raise GateError(422, "REPLACES_CLOSED", f"task '{t.get('title')}' replaces {tid}, which is "
                                        f"{row['status']} already")
                    if row["item_id"] == it["id"] and row["title"] == str(t["title"]).strip():
                        raise GateError(422, "BAD_PLAN", f"task '{t.get('title')}' replaces {tid}, which is itself "
                                        "(same item and title); give the new task a new title")
                    out.append((tid, f"{it['id']}: {str(t['title']).strip()}"))
    return out


def write_plan(conn: sqlite3.Connection, bus, project: dict, plan: dict, *, agent_id: str | None,
               actor_type: str = "agent", actor_id: str = "planner", scope: plan_scope.Scope | None = None,
               fill: dict[str, str] | None = None) -> dict:
    """Replace roadmap.yaml, write the specs, create tasks for new (item, title) pairs and raise their spec gates.
    Without a `scope` the plan may change everything but finished milestones."""
    pid, repo = project["id"], Path(project["repo_path"])
    roles = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM role WHERE project_id = ?", (pid,))
             if r["status"] == "active"}
    db.begin_write(conn)  # from here the checks, the cancels and the writes are one step (then REPO_LOCK, in restoring)
    plan, kept, closed = plan_scope.merge(conn, pid, plan, scope, item_done=item_done, norm=_norm, fill=fill)
    _check(plan, roles, kept, closed, _stored_waits(conn, pid))
    phase = conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0]
    if phase != "build":  # a design approval a person reversed: the plan would be for a design they refused
        raise GateError(409, "WRONG_PHASE", f"the project is in phase '{phase}', not 'build': the plan is not written")
    _check_drops(conn, pid, plan)
    replaced = _check_replaces(conn, pid, plan)
    plan_scope.check_replaced(conn, pid, [old for old, _ in replaced], scope, closed)
    later = {r["id"]: (r["goal"], r["features"]) for r in conn.execute(
        "SELECT id, goal, features FROM milestone WHERE project_id = ? AND goal IS NOT NULL", (pid,))}
    doc: dict = {"milestones": []}
    conn.execute("DELETE FROM milestone WHERE project_id = ?", (pid,))
    conn.execute("DELETE FROM roadmap_item WHERE project_id = ?", (pid,))
    new_tasks, specs_changed, previous, files = [], [], {}, {}
    for mi, m in enumerate(plan["milestones"]):
        goal, features = later.get(m["id"], (None, None))  # a person wrote these; a plan never does
        if goal is not None and not m.get("items"):
            m = {**m, "after": []}  # kept for later: it waits for nothing until it is planned
        conn.execute("INSERT INTO milestone (project_id, id, name, position, after_items, goal, features)"
                     " VALUES (?,?,?,?,?,?,?)", (pid, m["id"], m["name"].strip(), mi,
                                                json.dumps(m["after"]) if m.get("after") else None, goal, features))
        items = []
        for ii, it in enumerate(m.get("items") or []):
            spec_rel = f"specs/{it['id']}.md"
            conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path, after_items,"
                         " human_done, criteria_names) VALUES (?,?,?,?,?,?,?,?,?)",
                         (pid, it["id"], m["id"], it["title"].strip(), ii, spec_rel,
                          json.dumps(it["after"]) if it.get("after") else None, 1 if it.get("human_done") else 0,
                          json.dumps(it["criteria_names"]) if it.get("criteria_names") else None))
            if it["id"] in kept:  # its spec and tasks stay as they are
                items.append({"id": it["id"], "title": it["title"].strip(), "spec": spec_rel,
                              **({"after": it["after"]} if it.get("after") else {}),
                              **({"human_done": True} if it.get("human_done") else {}),
                              **({"criteria_names": it["criteria_names"]} if it.get("criteria_names") else {}),
                              "tasks": [{"title": t["title"].strip(), "owns": [_norm(x) for x in t["owns"]],
                                         **({"covers": t["covers"]} if t.get("covers") else {})}
                                        for t in it["tasks"] if t.get("status") != "cancelled"]})
                continue
            body = scrub_paths(it["spec"].strip()) + "\n"
            files[f".moshpit/{spec_rel}"] = body  # written below, with the roadmap and their commit
            old = conn.execute("SELECT body, status, approved_commit FROM spec WHERE project_id = ? AND item_id = ?",
                               (pid, it["id"])).fetchone()
            if not old or old["body"] != body:
                if old and old["status"] == "approved":  # a withdrawn changed-spec gate puts this back
                    previous[it["id"]] = {"body": old["body"], "approved_commit": old["approved_commit"]}
                elif old and old["status"] == "draft":  # an open changed gate already holds the approved text
                    carried = _open_changed_gate(conn, pid, it["id"])
                    if carried and carried.get("previous"):
                        previous[it["id"]] = carried["previous"]
                conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES (?,?,?, 'draft')"
                             " ON CONFLICT(project_id, item_id) DO UPDATE SET body = excluded.body, status = 'draft',"
                             " approved_commit = NULL", (pid, it["id"], body))
                specs_changed.append(it["id"])
                # the numbers now mean other criteria, also for a task this plan leaves out
                conn.execute("UPDATE task SET covers = NULL WHERE project_id = ? AND item_id = ?", (pid, it["id"]))
            covers = _task_covers(str(it["spec"]), it["tasks"])
            items.append({"id": it["id"], "title": it["title"].strip(), "spec": spec_rel,
                          **({"after": it["after"]} if it.get("after") else {}),
                          **({"human_done": True} if it.get("human_done") else {}),
                          **({"criteria_names": it["criteria_names"]} if it["criteria_names"] else {}),
                          "tasks": [{"title": t["title"].strip(), "owns": [_norm(x) for x in t["owns"]],
                                     **({"covers": c} if (c := covers[t["title"].strip()]) else {})}
                                    for t in it["tasks"]]})
            for t in it["tasks"]:
                role = t.get("role") or DEFAULT_ROLE
                title = t["title"].strip()
                owns = json.dumps([_norm(x) for x in t["owns"]])
                built = json.dumps(covers[title])
                have = conn.execute("SELECT id, status, description FROM task WHERE project_id = ? AND item_id = ?"
                                    " AND title = ?", (pid, it["id"], title)).fetchone()
                if have:
                    text = (t.get("description") or "").strip()
                    if text and it["id"] in specs_changed and have["status"] in ("spec", "ready"):
                        # written with the new spec: the old words can say the opposite. What moshpit added later stays
                        mark = f"Spec: .moshpit/{spec_rel}"
                        _, found, added = (have["description"] or "").partition(mark)
                        if found:  # else a person wrote the text
                            conn.execute("UPDATE task SET description = ? WHERE project_id = ? AND id = ?",
                                         (f"{text}\n\n{mark}" + added.replace(_rewritten_note(it["id"]), ""), pid,
                                          have["id"]))
                    conn.execute("UPDATE task SET owns = ?, covers = ? WHERE project_id = ? AND item_id = ? AND title = ?",
                                 (owns, built, pid, it["id"], title))
                    continue
                tid = f"T-{db.next_id(conn, pid, 'task')}"
                desc = (t.get("description") or "").strip() + f"\n\nSpec: .moshpit/{spec_rel}"
                conn.execute(
                    "INSERT INTO task (project_id, id, uid, item_id, phase_id, title, description, role_id, branch,"
                    " created_by, created_at, owns, covers) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, tid, db.new_uid(), it["id"], "build", title, desc.strip(), role,
                     WorktreeManager.branch_for(tid), agent_id or actor_id, db.now(), owns, built))
                audit.record(conn, pid, "created task", "task", tid, {"title": title, "item": it["id"], "role": role},
                             actor_type=actor_type, actor_id=agent_id or actor_id)
                tasks.apply_transition(conn, pid, tid, "spec", actor_type=actor_type, actor_id=agent_id or actor_id,
                                       note="spec written", via="plan")
                new_tasks.append((tid, it["id"], title, role))
        doc["milestones"].append({"id": m["id"], "name": m["name"].strip(),
                                  **({"goal": goal, "features": json.loads(features)} if goal is not None else {}),
                                  **({"after": m["after"]} if m.get("after") else {}), "items": items})
    cancelled, cancelled_rows = [], []
    for old, by in dict.fromkeys(replaced):
        if conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, old)).fetchone()["status"] \
                in ("done", "cancelled"):
            continue
        out = tasks.apply_transition(conn, pid, old, "cancelled", actor_type=actor_type, actor_id=agent_id or actor_id,
                                     note=f"replaced by {by}"[:200], via="plan")
        cancelled.append(out["id"])
        cancelled_rows.append(out)
    made = {f"{item}: {title}": tid for tid, item, title, _ in new_tasks}
    order.place_new(conn, pid, list(made.values()), [(old, made[by]) for old, by in replaced if by in made])
    files[".moshpit/roadmap.yaml"] = roadmap_text(doc)
    with restoring(repo, list(files)) as wrote:  # write and commit as one step; the database write lock is held
        for rel, text in files.items():
            save_file(repo, rel, text, "PLAN_NOT_SAVED")
            wrote[rel] = text.encode()
        commit = commit_paths(repo, [".moshpit/roadmap.yaml", ".moshpit/specs"], "Write roadmap and specs")
    audit.record(conn, pid, "wrote plan", "roadmap", "roadmap",
                 {"items": sum(len(m["items"]) for m in doc["milestones"]), "new_tasks": [t[0] for t in new_tasks],
                  "cancelled_tasks": cancelled, "commit": commit}, actor_type=actor_type, actor_id=agent_id or actor_id)
    conn.commit()
    for row in cancelled_rows:  # the UI shows them as cancelled without a reload
        tasks.publish_task(bus, pid, row)
    gates = []
    for tid, item, title, role in new_tasks:
        res = approvals.raise_gate(conn, bus, pid, "spec", f"Approve spec {item}: {title}", task_id=tid,
                                   agent_id=agent_id, role=None if agent_id else "planner",
                                   payload={"item_id": item, "spec_path": f".moshpit/specs/{item}.md", "task_role": role})
        gates.append({"task_id": tid, "approval_id": res.approval["id"] if res.approval else None,
                      "outcome": res.outcome})
    new_items, made_now = {t[1] for t in new_tasks}, {t[0] for t in new_tasks}
    for item in dict.fromkeys([*specs_changed, *(t[1] for t in new_tasks)]):
        only = None
        if item in new_items:  # the new tasks have their cards; the older ones of the item may need one
            back = _sent_back_tasks(conn, pid, project["repo_path"], item)
            only = [r["id"] for r in conn.execute("SELECT id, status FROM task WHERE project_id = ? AND item_id = ?"
                                                  " ORDER BY rowid", (pid, item))
                    if r["id"] not in made_now and (r["id"] in back or r["status"] == "ready" and item in specs_changed)]
            if not only:
                continue
        gates.append(_changed_spec_gate(conn, bus, pid, item, agent_id, actor_type, agent_id or actor_id,
                                        previous.get(item), only=only))
    publish(bus, pid, "plan", event="written", tasks=[t[0] for t in new_tasks])
    return {"tasks": [{"task_id": t[0], "item_id": t[1], "title": t[2], "role": t[3]} for t in new_tasks],
            "spec_gates": gates, "specs_changed": specs_changed, "cancelled": cancelled, "commit": commit}


def ask_for_draft(conn, bus, pid: str, item: str, actor_id: str, mgr=None) -> dict:
    """A person asks for the approval of a draft spec that no open gate asks about. The gate is the one a changed spec
    goes to, so its tasks wait for it and approving releases them. One write transaction from the checks to the gate:
    a spec has one open approval, and a second request gets that one."""
    from moshpit.flow import stall  # lazy: stall imports this module
    events: list = []
    db.begin_write(conn)
    try:
        if not conn.execute("SELECT 1 FROM spec WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone():
            raise GateError(404, "SPEC_NOT_FOUND", f"no spec for item '{item}'")
        have = conn.execute("SELECT id, task_id FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'open'"
                            " AND json_extract(payload, '$.item_id') = ? ORDER BY rowid DESC LIMIT 1",
                            (pid, item)).fetchone()
        if have:
            return {"task_id": have["task_id"], "item_id": item, "approval_id": have["id"], "outcome": "pending"}
        if stall.planner_has_specs(conn, pid, mgr):
            raise GateError(409, "SPEC_WITH_PLANNER", f"the planner has the spec of '{item}'; wait for what it writes")
        if item not in {d["item"] for d in stall.draft_specs(conn, pid)}:  # drafts only
            raise GateError(409, "SPEC_NOT_WAITING", f"the spec of '{item}' does not wait to be asked for")
        out = _changed_spec_gate(conn, bus, pid, item, None, "human", actor_id, defer=events)
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()
    for event, approval in events:
        approvals.publish(bus, event, approval)
    return out


def _open_changed_gate(conn, pid: str, item: str) -> dict | None:
    """The payload of the newest open changed-spec gate of this item, if any."""
    for r in conn.execute("SELECT payload FROM approval WHERE project_id = ? AND gate = 'spec' AND status = 'open'"
                          " ORDER BY rowid DESC", (pid,)):
        p = json.loads(r["payload"] or "{}")
        if p.get("changed") and p.get("item_id") == item:
            return p
    return None


def _spec_cards(conn, pid: str, tid: str) -> list[sqlite3.Row]:
    """The spec approvals that ask about this task, oldest first."""
    return conn.execute("SELECT id, status, decider_kind FROM approval WHERE project_id = ?1 AND gate = 'spec' AND"
                        " (task_id = ?2 OR EXISTS (SELECT 1 FROM json_each(payload, '$.held_tasks') WHERE value = ?2))"
                        " ORDER BY rowid", (pid, tid)).fetchall()


def _refusals(conn, pid: str, tid: str) -> list[tuple[int, bool]]:
    """(audit row, by a person) for each no to the spec of this task since it was last approved. A person says no by
    rejecting (the control MCP acts for one) or by reversing an approval."""
    out = []
    for card in reversed(_spec_cards(conn, pid, tid)):
        if card["status"] == "approved":
            break
        if card["status"] not in ("rejected", "reversed"):
            continue
        row = conn.execute("SELECT id, json_extract(detail, '$.previous_status') AS was FROM audit_event WHERE"
                           " project_id = ? AND object_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                           (pid, card["id"], f"{card['status']} approval")).fetchone()
        if card["status"] == "reversed" and row["was"] != "approved":
            break  # a person overturned a no
        out.append((row["id"], card["status"] == "reversed" or card["decider_kind"] in ("human", "mcp")))
    return out


def _rewritten_since(conn, pid: str, repo: str, item: str, refusals: list[tuple[int, bool]]) -> bool:
    """The spec of the item differs now from each text that was refused. False when such a text cannot be read."""
    now = conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone()
    for at, _ in refusals:
        wrote = conn.execute("SELECT json_extract(detail, '$.commit') AS sha FROM audit_event WHERE project_id = ? AND"
                             " action = 'wrote plan' AND id < ? AND sha IS NOT NULL ORDER BY id DESC LIMIT 1",
                             (pid, at)).fetchone()
        then = wrote and blob_at(repo, wrote["sha"], f".moshpit/specs/{item}.md")
        if then is None or then == now["body"].encode():
            return False
    return True


def _sent_back_tasks(conn, pid: str, repo: str, item: str) -> list[str]:
    """Tasks of the item in spec that were refused, have no open card, and have a spec written again since."""
    out = []
    for t in conn.execute("SELECT id FROM task WHERE project_id = ? AND item_id = ? AND status = 'spec' ORDER BY rowid",
                          (pid, item)).fetchall():
        if any(c["status"] == "open" for c in _spec_cards(conn, pid, t["id"])):
            continue
        refusals = _refusals(conn, pid, t["id"])
        if refusals and _rewritten_since(conn, pid, repo, item, refusals):
            out.append(t["id"])
    return out


def _rewritten_note(item: str) -> str:
    return f"\n\nThe spec of {item} was rewritten after the text above. Where they differ, the spec holds."


def ask_for_left_specs(conn, bus, pid: str) -> None:
    """A task is left in spec for good when its card was rejected and the spec was then written again and approved on
    the card of another task. Raise a card for it. One transaction for each item: no note on a task without a card."""
    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()[0]
    for row in conn.execute("SELECT item_id FROM spec WHERE project_id = ? AND status = 'approved'", (pid,)).fetchall():
        item = row["item_id"]
        events: list = []
        db.begin_write(conn)
        if left := _sent_back_tasks(conn, pid, repo, item):
            for tid in left:  # its words are older than the spec, and moshpit does not have newer ones
                conn.execute("UPDATE task SET description = description || ? WHERE project_id = ? AND id = ?",
                             (_rewritten_note(item), pid, tid))
            out = _changed_spec_gate(conn, bus, pid, item, None, "moshpit", "moshpit", defer=events, only=left)
            if out["outcome"] == "denied":
                conn.rollback()
                continue
        conn.commit()
        for event, approval in events:
            approvals.publish(bus, event, approval)


def _changed_spec_gate(conn, bus, pid: str, item: str, agent_id, actor_type: str, actor_id,
                       previous: dict | None = None, defer: list | None = None, only: list[str] | None = None) -> dict:
    """A replan changed the spec of an item with tasks already planned: its ready tasks wait again, and the
    changed spec goes to a gate like a new one. `only`: the tasks it holds, when the item also has new tasks:
    those have gates of their own. A card that holds a task a person refused is for a person."""
    title = conn.execute("SELECT title FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, item)).fetchone()[0]
    held = []
    for t in conn.execute("SELECT id FROM task WHERE project_id = ? AND item_id = ? AND status = 'ready' ORDER BY rowid",
                          (pid, item)).fetchall():
        if only is not None and t["id"] not in only:
            continue
        conn.execute("UPDATE task SET status = 'spec' WHERE project_id = ? AND id = ?", (pid, t["id"]))
        audit.record(conn, pid, "changed task status", "task", t["id"],
                     {"from": "ready", "to": "spec", "note": "spec changed by a replan", "via": "plan"},
                     actor_type=actor_type, actor_id=actor_id)
        held.append(t["id"])
    # tasks still in spec after an earlier changed-spec gate was rejected have no gate of their own; without
    # them in held_tasks, approving the resubmitted spec released nothing.
    for t in conn.execute("SELECT id FROM task WHERE project_id = ? AND item_id = ? AND status = 'spec' ORDER BY rowid",
                          (pid, item)).fetchall():
        if only is not None and t["id"] not in only:
            continue
        if t["id"] not in held and not conn.execute(
                "SELECT 1 FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'spec' AND status = 'open'",
                (pid, t["id"])).fetchone():
            held.append(t["id"])
    for tid in (_open_changed_gate(conn, pid, item) or {}).get("held_tasks") or []:  # carry the older gate's tasks
        row = conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
        if row and row["status"] == "spec" and tid not in held:
            held.append(tid)
    if defer is None:  # else the caller owns the transaction
        conn.commit()
    now = conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone()
    payload = {"item_id": item, "spec_path": f".moshpit/specs/{item}.md", "changed": True, "held_tasks": held,
               "changed_body": now["body"] if now else None, **({"previous": previous} if previous else {})}
    if any(person for tid in held for _, person in _refusals(conn, pid, tid)):
        payload["person_refused"] = True
    res = approvals.raise_gate(conn, bus, pid, "spec", f"Approve changed spec {item}: {title}",
                               task_id=held[0] if held else None, agent_id=agent_id,
                               role=None if agent_id else "planner", payload=payload, defer=defer)
    return {"task_id": held[0] if held else None, "item_id": item,
            "approval_id": res.approval["id"] if res.approval else None, "outcome": res.outcome}


def get_roadmap(conn: sqlite3.Connection, pid: str) -> dict:
    tasks_by_item: dict[str, list[dict]] = {}
    for t in conn.execute("SELECT * FROM task WHERE project_id = ? AND item_id IS NOT NULL ORDER BY rowid", (pid,)):
        tasks_by_item.setdefault(t["item_id"], []).append(
            {**{k: t[k] for k in ("id", "title", "status", "role_id", "agent_id", "branch")},
             "covers": json.loads(t["covers"]) if t["covers"] else None})
    specs = {s["item_id"]: s for s in conn.execute("SELECT * FROM spec WHERE project_id = ?", (pid,))}
    out = []
    for m in conn.execute("SELECT * FROM milestone WHERE project_id = ? ORDER BY position", (pid,)):
        items = []
        for it in conn.execute("SELECT * FROM roadmap_item WHERE project_id = ? AND milestone_id = ? ORDER BY position",
                               (pid, m["id"])):
            ts = tasks_by_item.get(it["id"], [])
            states = set(_item_states(conn, pid, it["id"]))
            status = ("backlog" if not states else "done" if states == {"done"} else
                      "building" if states & {"building", "review", "stuck"} else "spec")
            mark = item_mark(conn, pid, it["id"])
            if it["human_done"] and not mark and status == "done":
                status = "waits_for_human"  # its tasks are done, a human has not marked it
            elif mark:
                status = "done"
            sp = specs.get(it["id"])
            items.append({"id": it["id"], "title": it["title"], "status": status, "spec_path": it["spec_path"],
                          "spec_status": sp["status"] if sp else None, "tasks": ts,
                          "after": json.loads(it["after_items"] or "[]"), "held_by": item_hold(conn, pid, it["id"]),
                          "human_done": bool(it["human_done"]), "mark": mark,
                          "criteria_names": json.loads(it["criteria_names"] or "{}")})
        done = items and all(i["status"] == "done" for i in items)
        later = {"goal": m["goal"], "features": json.loads(m["features"])} if m["goal"] is not None else {}
        out.append({"id": m["id"], "name": m["name"], "after": json.loads(m["after_items"] or "[]"), **later,
                    "status": "done" if done else
                    "active" if any(i["status"] != "backlog" for i in items) else "planned", "items": items})
    return {"milestones": out}


# Holds ---------------------------------------------------------------------------------

def item_mark(conn: sqlite3.Connection, pid: str, item_id: str) -> dict | None:
    r = conn.execute("SELECT note, marked_by, marked_at FROM item_mark WHERE project_id = ? AND item_id = ?",
                     (pid, item_id)).fetchone()
    return dict(r) if r else None


# the audit action on an item whose last open task, its test task, was closed with a replaced code task
FINISHED_WITH_REPLACED = "finished with replaced task"


def _item_states(conn: sqlite3.Connection, pid: str, item_id: str) -> list[str]:
    """The states of the item's tasks that are not cancelled. An item whose work merged with a replaced task has none
    left, and reads as done."""
    states = [r["status"] for r in conn.execute(
        "SELECT status FROM task WHERE project_id = ? AND item_id = ? AND status != 'cancelled'", (pid, item_id))]
    if not states and (r := conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'item'"
                                         " AND object_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                                         (pid, item_id, FINISHED_WITH_REPLACED)).fetchone()):
        # the mark counts for the tasks the item had then: work added later and dropped was never built
        have = {t["id"] for t in conn.execute("SELECT id FROM task WHERE project_id = ? AND item_id = ?", (pid, item_id))}
        if have <= set(json.loads(r["detail"])["tasks"]):
            return ["done"]
    return states


def item_done(conn: sqlite3.Connection, pid: str, item_id: str) -> bool:
    """An item is done when it has tasks and every task that is not cancelled is done. An item marked human_done is
    done only when a human marked it: its tasks may be the prep, the real work is a person's (a measurement)."""
    row = conn.execute("SELECT human_done FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, item_id)).fetchone()
    if row and row["human_done"]:
        return item_mark(conn, pid, item_id) is not None
    states = _item_states(conn, pid, item_id)
    return bool(states) and all(s == "done" for s in states)


def waiting_for_human(conn: sqlite3.Connection, pid: str) -> list[dict]:
    """human_done items with every task done and no mark yet, that something waits for."""
    out = []
    for it in conn.execute("SELECT id, title FROM roadmap_item WHERE project_id = ? AND human_done = 1 ORDER BY rowid",
                           (pid,)).fetchall():
        states = _item_states(conn, pid, it["id"])
        if states and all(s == "done" for s in states) and not item_mark(conn, pid, it["id"]):
            out.append({"id": it["id"], "title": it["title"]})
    return out


def mark_item_done(conn: sqlite3.Connection, pid: str, item_id: str, note: str, *, actor_id: str) -> dict:
    """A human marks a human_done item done, with the result or the written waiver as the note. HTTP only: not an
    MCP tool, so neither the lead nor an outside agent can do it."""
    row = conn.execute("SELECT human_done FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, item_id)).fetchone()
    if not row:
        raise GateError(404, "NOT_FOUND", f"no item {item_id}")
    if not row["human_done"]:
        raise GateError(409, "NOT_HUMAN_DONE", f"{item_id} is done when its tasks are done; it takes no mark")
    if not (note or "").strip():
        raise GateError(422, "NOTE_REQUIRED", "say what was done: the measured result, or the written waiver")
    if item_mark(conn, pid, item_id):
        raise GateError(409, "ALREADY_MARKED", f"{item_id} is already marked done")
    conn.execute("INSERT INTO item_mark (project_id, item_id, note, marked_by, marked_at) VALUES (?,?,?,?,?)",
                 (pid, item_id, note.strip(), actor_id, db.now()))
    audit.record(conn, pid, "marked item done", "item", item_id, {"note": note.strip()}, actor_type="human",
                 actor_id=actor_id)
    conn.commit()
    return {"item_id": item_id, **(item_mark(conn, pid, item_id) or {})}


def item_hold(conn: sqlite3.Connection, pid: str, item_id: str | None) -> list[str]:
    """The items that must be done before tasks of this item start: its own `after` and its milestone's."""
    if not item_id:
        return []
    it = conn.execute("SELECT r.after_items AS a, m.after_items AS b FROM roadmap_item r LEFT JOIN milestone m"
                      " ON m.project_id = r.project_id AND m.id = r.milestone_id WHERE r.project_id = ? AND r.id = ?",
                      (pid, item_id)).fetchone()
    if not it:
        return []
    need = list(dict.fromkeys(json.loads(it["a"] or "[]") + json.loads(it["b"] or "[]")))
    return [x for x in need if not item_done(conn, pid, x)]


def task_hold(conn: sqlite3.Connection, pid: str, task: dict) -> list[str]:
    """Items to finish first, then earlier tasks of the same item that own some of the same files."""
    held = item_hold(conn, pid, task.get("item_id"))
    mine = json.loads(task.get("owns") or "[]")
    if not mine or not task.get("item_id"):
        return held
    rows = conn.execute("SELECT id, owns FROM task WHERE project_id = ? AND item_id = ? AND id != ?"
                        " AND status NOT IN ('done', 'cancelled') AND rowid < (SELECT rowid FROM task"
                        " WHERE project_id = ? AND id = ?) ORDER BY rowid",
                        (pid, task["item_id"], task["id"], pid, task["id"])).fetchall()
    return held + [r["id"] for r in rows if overlaps(mine, json.loads(r["owns"] or "[]"))]


ROADMAP_UNREADABLE = ("roadmap.yaml cannot be read, so the order was not changed. "
                      "Ask the planner to write the plan again.")


def read_roadmap(repo: Path) -> str | None:
    """roadmap.yaml as text, or None when there is none. No link below the repo is followed."""
    try:
        data = snapshot(repo, ".moshpit/roadmap.yaml")
        return None if data is None else data.decode()
    except (NotARegularFile, FileTooLarge, UnicodeDecodeError):  # the file itself
        raise GateError(409, "ROADMAP_FILE_UNREADABLE", ROADMAP_UNREADABLE) from None
    except ReadError as e:  # a folder above it, most often a link
        raise refused("roadmap.yaml", e, "ROADMAP_WRITE_FAILED") from None


def _check_new_after(conn: sqlite3.Connection, pid: str, kind: str, target: str, after: list[str]) -> None:
    """Refuse a loop through a link this change adds. A loop from before does not block other changes."""
    ms = {r["id"]: {"after": json.loads(r["after_items"] or "[]"), "items": []}
          for r in conn.execute("SELECT id, after_items FROM milestone WHERE project_id = ?", (pid,))}
    nodes = {"milestone": ms, "item": {}}
    for r in conn.execute("SELECT id, milestone_id, after_items FROM roadmap_item WHERE project_id = ? ORDER BY rowid", (pid,)):
        node = {"id": r["id"], "after": json.loads(r["after_items"] or "[]")}
        nodes["item"][r["id"]] = node
        ms[r["milestone_id"]]["items"].append(node)
    node = nodes[kind][target]
    added = [x for x in after if x not in node["after"]]
    node["after"] = after
    items = [i["id"] for i in node["items"]] if kind == "milestone" else [target]
    _refuse_loop(_direct_waits(list(ms.values())), [(i, x) for i in items for x in added])


def set_after(conn: sqlite3.Connection, project: dict, kind: str, target: str, after: list[str], *, actor_id: str,
              guard: Callable[[sqlite3.Connection, set[str]], None] | None = None) -> dict:
    """The human sets what a milestone or an item waits for. Writes the DB and roadmap.yaml, and commits.
    `guard(conn, items)` runs inside the write transaction, before any write, with the items the change touches."""
    pid, repo = project["id"], Path(project["repo_path"])
    table = {"milestone": "milestone", "item": "roadmap_item"}[kind]
    db.begin_write(conn)  # the database write lock first, then REPO_LOCK (lock order); the checks read under it
    if not conn.execute(f"SELECT 1 FROM {table} WHERE project_id = ? AND id = ?", (pid, target)).fetchone():
        raise GateError(404, "NOT_FOUND", f"no {kind} {target}")
    items = {r["id"]: r["milestone_id"] for r in conn.execute("SELECT id, milestone_id FROM roadmap_item WHERE project_id = ?", (pid,))}
    own = {i for i, m in items.items() if m == target} if kind == "milestone" else {target}
    _check_after(after, set(items), own, f"{kind} {target}")
    if after and kind == "milestone" and conn.execute(
            "SELECT 1 FROM milestone WHERE project_id = ? AND id = ? AND goal IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM roadmap_item WHERE project_id = ? AND milestone_id = ?)", (pid, target, pid, target)).fetchone():
        # no plan may change it, so a hold on an item that a later plan cuts would refuse that plan for good
        raise GateError(409, "MILESTONE_KEPT", f"{target} is kept for later; set what it waits for once it is planned")
    if guard:  # read under the write lock: a state that changes after this point waits for our commit
        guard(conn, {target} if kind == "item" else
              {r["id"] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? AND milestone_id = ?", (pid, target))})
    _check_new_after(conn, pid, kind, target, after)
    conn.execute(f"UPDATE {table} SET after_items = ? WHERE project_id = ? AND id = ?",
                 (json.dumps(after) if after else None, pid, target))
    with restoring(repo, [".moshpit/roadmap.yaml"]) as wrote:  # read, write, commit: one step; the database lock is held
        doc = yaml.safe_load(read_roadmap(repo) or "")  # a refusal rolls the UPDATE above back with the connection
        if doc:
            for m in doc.get("milestones") or []:
                for node in ([m] if kind == "milestone" and m.get("id") == target else
                             [i for i in m.get("items") or [] if kind == "item" and i.get("id") == target]):
                    if after:
                        node["after"] = after
                    else:
                        node.pop("after", None)
            text = roadmap_text(doc)
            save_file(repo, ".moshpit/roadmap.yaml", text, "ROADMAP_WRITE_FAILED")
            wrote[".moshpit/roadmap.yaml"] = text.encode()
        commit = commit_paths(repo, [".moshpit/roadmap.yaml"],
                              f"Set {target} to wait for {', '.join(after) or 'nothing'}")
    audit.record(conn, pid, "set hold", kind, target, {"after": after, "commit": commit}, actor_type="human", actor_id=actor_id)
    conn.commit()
    return {"kind": kind, "id": target, "after": after, "commit": commit}


def spec_diff(repo: Path | str, rel: str, max_chars: int = 20000) -> str:
    """What changed in a spec, for the batch review. Uncommitted change: HEAD against the file.
    Committed: the last two versions of the file. A new file shows in full."""
    from moshpit.flow.gitio import git

    if git(repo, "status", "--porcelain", "--", rel, check=False).stdout.strip():
        out = git(repo, "diff", "--no-color", "HEAD", "--", rel, check=False).stdout
        if not out:  # not tracked yet
            f = Path(repo) / rel
            out = "".join("+" + line for line in read_text_safe(f).splitlines(keepends=True)) if f.is_file() else ""
    else:
        shas = git(repo, "log", "-n", "2", "--format=%H", "--", rel, check=False).stdout.split()
        if len(shas) == 2:
            out = git(repo, "diff", "--no-color", shas[1], shas[0], "--", rel, check=False).stdout
        elif shas:
            out = git(repo, "show", "--no-color", "--format=", shas[0], "--", rel, check=False).stdout
        else:
            out = ""
    return out[:max_chars] + ("\n... (cut)" if len(out) > max_chars else "")


def spec_review(conn: sqlite3.Connection, pid: str, repo: Path | str) -> list[dict]:
    """Every open spec gate with its spec diff, oldest first, to decide in one sitting."""
    out = []
    for a in conn.execute("SELECT id, title, task_id, payload, created_at FROM approval WHERE project_id = ? AND"
                          " gate = 'spec' AND status = 'open' ORDER BY rowid", (pid,)).fetchall():
        p = json.loads(a["payload"] or "{}")
        item = p.get("item_id")
        if not item and a["task_id"]:
            row = conn.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, a["task_id"])).fetchone()
            item = row["item_id"] if row else None
        rel = p.get("spec_path") or (f".moshpit/specs/{item}.md" if item else None)
        out.append({"approval_id": a["id"], "title": a["title"], "task_id": a["task_id"], "item_id": item,
                    "changed": bool(p.get("changed")), "held_tasks": p.get("held_tasks") or [],
                    "spec_path": rel, "created_at": a["created_at"],
                    "diff": spec_diff(repo, rel) if rel else ""})
    return out
