"""What a plan write may change. A finished milestone is closed to every plan. A scoped plan changes only the items
its scope names and adds items only to the milestones it names. moshpit keeps the rest from the database, so the
planner need not send it; what it does send of it must be unchanged. The scope is set by moshpit, never read from
the plan."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn

from moshpit.gates import tasks
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths

RUNNING = ("building", "review")
RESEND = ("Send an item with work being built or reviewed exactly as it is, its spec copied from "
          ".moshpit/specs/<id>.md, and do not leave it out.")


@dataclass(frozen=True)
class Scope:
    items: frozenset[str] = frozenset()  # existing items the plan may change or cut
    new_in: frozenset[str] = frozenset()  # milestones that may get new items (one that does not exist yet too)


def _current(conn: sqlite3.Connection, pid: str, item_done: Callable[[sqlite3.Connection, str, str], bool]) -> list[dict]:
    """The roadmap in the shape of a plan. `open_tasks` are the ones still to build."""
    specs = {r["item_id"]: r["body"] for r in conn.execute("SELECT item_id, body FROM spec WHERE project_id = ?", (pid,))}
    out = []
    for m in conn.execute("SELECT * FROM milestone WHERE project_id = ? ORDER BY position", (pid,)).fetchall():
        items = []
        for it in conn.execute("SELECT * FROM roadmap_item WHERE project_id = ? AND milestone_id = ? ORDER BY position",
                               (pid, m["id"])).fetchall():
            rows = conn.execute("SELECT title, owns, status, covers FROM task WHERE project_id = ? AND item_id = ? ORDER BY rowid",
                                (pid, it["id"])).fetchall()
            ts = [{"title": t["title"], "owns": json.loads(t["owns"] or "[]"), "status": t["status"],
                   "covers": json.loads(t["covers"] or "[]")} for t in rows]
            items.append({"id": it["id"], "title": it["title"], "spec": specs.get(it["id"]),
                          "after": json.loads(it["after_items"] or "[]"), "human_done": bool(it["human_done"]),
                          "tasks": ts, "criteria_names": json.loads(it["criteria_names"] or "{}")})
        out.append({"id": m["id"], "name": m["name"], "after": json.loads(m["after_items"] or "[]"), "items": items,
                    "later": m["goal"] is not None and not items,  # kept for later by a person
                    "closed": bool(items) and all(item_done(conn, pid, i["id"]) for i in items)})
    return out


def _ids(value: Any) -> set | None:
    return set(value or []) if isinstance(value or [], list) and all(isinstance(x, str) for x in value or []) else None


def _differs(old: dict, sent: dict, norm: Callable[[str], str], *, partial: bool) -> bool:
    """Would writing `sent` change the item? With `partial` a field that was not sent is left as it is."""
    if "title" in sent or not partial:
        if str(sent.get("title", "")).strip() != old["title"]:
            return True
    if "spec" in sent or not partial:
        if scrub_paths(str(sent.get("spec", "")).strip()) + "\n" != old["spec"]:
            return True
    if ("after" in sent or not partial) and _ids(sent.get("after")) != set(old["after"]):
        return True
    if ("human_done" in sent or not partial) and bool(sent.get("human_done")) != old["human_done"]:
        return True
    have = {t["title"]: sorted(t["owns"]) for t in old["tasks"]}
    for t in sent.get("tasks") or []:
        name = str(t.get("title", "")).strip() if isinstance(t, dict) else None
        if name not in have or t.get("replaces"):
            return True
        if "owns" in t:
            owns = t["owns"]
            if not isinstance(owns, list) or not all(isinstance(x, str) for x in owns):
                return True
            if sorted(norm(x) for x in tasks.clean_owns(owns)) != have[name]:
                return True
    return False


def _sent(plan: dict) -> list[dict] | None:
    """The plan's milestones, each with a unique id; None when the shape is wrong (the plan check says how)."""
    ms = plan.get("milestones")
    if not isinstance(ms, list) or not all(isinstance(m, dict) for m in ms):
        return None
    if not all(isinstance(m.get("items") or [], list) and all(isinstance(i, dict) for i in m.get("items") or [])
               for m in ms):
        raise GateError(422, "BAD_PLAN", "every milestone item must be an object with an id and a title")
    for what, ids in (("milestone", [str(m.get("id")) for m in ms]),
                      ("item", [str(i.get("id")) for m in ms for i in m.get("items") or []])):
        twice = sorted({x for x in ids if ids.count(x) > 1})
        if twice:
            raise GateError(422, "BAD_PLAN", f"{what} id {twice[0]} is used twice")
    return ms


def _idle(iid: str, running: list[str]) -> None:
    if running:
        raise GateError(409, "TASK_ACTIVE", f"item {iid} has work running ({', '.join(running)}): it cannot be changed, "
                        "cut or have a task replaced now. Send it exactly as it is, its spec copied from "
                        f".moshpit/specs/{iid}.md, and do not leave it out; or ask the lead to stop the task first")


def merge(conn: sqlite3.Connection, pid: str, plan: dict, scope: Scope | None, *,
          item_done: Callable[[sqlite3.Connection, str, str], bool], norm: Callable[[str], str], fill: dict[str, str] | None = None
          ) -> tuple[dict, set[str], set[str]]:
    """Check the plan against what it may change and fill in the rest. Returns (the whole plan, the ids of the items
    kept as they are, the ids of the closed milestones). The caller holds the write lock. `fill` (id to name) are the
    kept milestones this planner was told to plan: an unscoped plan may give them items, and makes no new milestone."""
    sent = _sent(plan)
    fill = fill or {}
    wanted = ", ".join(fill)
    old = _current(conn, pid, item_done)
    closed = {m["id"] for m in old if m["closed"]}
    if sent is None:
        return plan, set(), closed
    by_m = {m["id"]: m for m in old}
    by_item = {i["id"]: (m["id"], i) for m in old for i in m["items"]}
    later = {m["id"] for m in old if m["later"]}

    def refuse(mid: str, what: str) -> NoReturn:
        if mid in closed:
            raise GateError(409, "MILESTONE_CLOSED", f"{what}: milestone {mid} is finished, no plan changes it. Leave it "
                            "out of the plan and it is kept as it is")
        if scope is None and mid in fill:
            raise GateError(409, "OUT_OF_SCOPE", f'{what}: {mid} is a milestone to plan now: send it with its name '
                            f'"{fill[mid]}" as it is')
        if scope is None and fill and (mid not in by_m or mid in later):
            raise GateError(409, "OUT_OF_SCOPE", f"{what}: the person asked for the kept milestone {wanted} to be planned. "
                            f"Only what was asked for goes into {wanted}. moshpit makes no other new milestone for "
                            "this plan: leave other work out of it")
        if scope is None and mid in later:
            raise GateError(409, "OUT_OF_SCOPE", f"{what}: milestone {mid} is kept for later and starts only when a "
                            "person starts it. Leave it out of the plan and it is kept; give new work another id")
        raise GateError(409, "OUT_OF_SCOPE", f"{what}: this is outside what was accepted. Send only the items you were "
                        "asked to change or add; the rest is kept as it is")

    def may_change(iid: str) -> bool:
        return by_item[iid][0] not in closed and (scope is None or iid in scope.items)

    def may_add(mid: str) -> bool:
        if mid in closed:
            return False
        if scope is not None:
            return mid in scope.new_in
        if fill and mid not in by_m:
            return False
        return mid in fill or mid not in later

    def running(iid: str) -> list[str]:
        return [t["title"] for t in by_item[iid][1]["tasks"] if t["status"] in RUNNING]

    frozen: set[str] = set()  # sent unchanged while work runs: written from the database, not from what was sent
    for m in sent:
        mid, om = str(m.get("id")), by_m.get(str(m.get("id")))
        if om is None:
            if not may_add(mid):
                refuse(mid, f"new milestone {mid}")
        elif mid in closed or mid in later or scope is not None:
            if str(m.get("name", "")).strip() != om["name"]:
                refuse(mid, f"name of milestone {mid}")
            if "after" in m and not may_add(mid) and _ids(m["after"]) != set(om["after"]):
                refuse(mid, f"after of milestone {mid}")
        for it in m.get("items") or []:
            iid = str(it.get("id"))
            if iid not in by_item:
                if not may_add(mid):
                    refuse(mid, f"new item {iid}")
                continue
            omid, oit = by_item[iid]
            if may_change(iid):
                if mid != omid and not may_add(mid):
                    refuse(mid, f"item {iid} moved to milestone {mid}")
                if mid != omid or _differs(oit, it, norm, partial=False):
                    _idle(iid, running(iid))
                elif running(iid):
                    frozen.add(iid)
            elif mid != omid or _differs(oit, it, norm, partial=True):
                refuse(mid if mid in closed else omid, f"item {iid}")
    later -= {str(m.get("id")) for m in sent if str(m.get("id")) in fill and m.get("items")}  # written as sent
    remove = _ids(plan.get("remove")) or set()  # a wrong shape is refused by the drop check
    for iid in sorted(remove & set(by_item)):
        if not may_change(iid):
            refuse(by_item[iid][0], f"plan.remove names {iid}")
        _idle(iid, running(iid))

    sent_items = {str(i.get("id")): (str(m.get("id")), i) for m in sent for i in m.get("items") or []}
    kept: set[str] = set()

    def keep(item: dict) -> dict:
        kept.add(item["id"])
        return item

    if scope is None:  # the planner's order; a closed milestone as it was, at its old place when it was left out
        out = []
        for m in sent:
            if (mid := str(m.get("id"))) in later:
                continue
            if mid in closed:
                out.append({**by_m[mid], "items": [keep(i) for i in by_m[mid]["items"]]})
                continue
            out.append({**m, "items": [keep(by_item[iid][1]) if (iid := str(i.get("id"))) in frozen else i
                                       for i in m.get("items") or []]})
        for at, om in enumerate(old):
            if om["closed"] and om["id"] not in {str(m.get("id")) for m in out}:
                out.insert(at, {**om, "items": [keep(i) for i in om["items"]]})
        out += [om for om in old if om["id"] in later]  # after all planned work, in the order the person gave them
        return {**plan, "milestones": out}, kept, closed
    by_sent = {str(m.get("id")): m for m in sent}
    out = []
    for om in old:
        m, items = by_sent.get(om["id"], {}), []
        for oit in om["items"]:
            iid = oit["id"]
            if iid in remove:
                continue
            if iid in sent_items and may_change(iid) and iid not in frozen:
                if sent_items[iid][0] == om["id"]:
                    items.append(sent_items[iid][1])
            else:
                items.append(keep(oit))
        items += [i for i in m.get("items") or [] if by_item.get(str(i.get("id")), (None,))[0] != om["id"]
                  and (str(i.get("id")) not in by_item or may_change(str(i.get("id"))))]
        after = m["after"] if "after" in m and may_add(om["id"]) else om["after"]
        out.append({"id": om["id"], "name": om["name"], "after": after, "items": items})
    out += [m for m in sent if str(m.get("id")) not in by_m]
    return {**plan, "milestones": out}, kept, closed


def check_replaced(conn: sqlite3.Connection, pid: str, replaced: list[str], scope: Scope | None,
                   closed: set[str]) -> None:
    """A replaced task is cancelled, which changes its item: the same rules hold as for an item sent changed."""
    for tid in replaced:
        row = conn.execute("SELECT t.item_id, r.milestone_id FROM task t LEFT JOIN roadmap_item r ON r.project_id ="
                           " t.project_id AND r.id = t.item_id WHERE t.project_id = ? AND t.id = ?", (pid, tid)).fetchone()
        iid = row["item_id"]
        if row["milestone_id"] in closed:
            raise GateError(409, "MILESTONE_CLOSED", f"{tid} is a task of the finished milestone {row['milestone_id']}: "
                            "no new task replaces it")
        if scope is not None and iid not in scope.items:
            raise GateError(409, "OUT_OF_SCOPE", f"{tid} is a task of an item outside what was accepted: no new task "
                            "replaces it")
        _idle(iid, [r["title"] for r in conn.execute(
            "SELECT title FROM task WHERE project_id = ? AND item_id = ? AND status IN (?,?) ORDER BY rowid",
            (pid, iid, *RUNNING))])
