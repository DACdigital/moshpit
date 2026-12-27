"""The one order of the open tasks: `task.place`, a number per open task of the roadmap, 1 at the top.

A plan gives a new task its place and leaves the other tasks in the order they have; an acceptance test task goes before
the code of its item. Any other task made outside a plan has no place and goes last. The starter and the run queue follow
this order."""

import sqlite3

OPEN = "status NOT IN ('done', 'cancelled')"
TOP_FIRST = "place IS NULL, place, rowid"  # ORDER BY for tasks: the starter takes them in this order


def open_order(c: sqlite3.Connection, pid: str) -> list[str]:
    """The ids of the open tasks, top first."""
    return [r["id"] for r in c.execute(f"SELECT id FROM task WHERE project_id = ? AND {OPEN}"
                                       f" ORDER BY {TOP_FIRST}", (pid,))]


def _item_keys(c: sqlite3.Connection, pid: str) -> dict[str, tuple[int, int]]:
    """item id -> where it stands in the roadmap: (milestone position, position inside it)."""
    return {r["id"]: (r["m"], r["i"]) for r in c.execute(
        "SELECT i.id, m.position AS m, i.position AS i FROM roadmap_item i JOIN milestone m"
        " ON m.project_id = i.project_id AND m.id = i.milestone_id WHERE i.project_id = ?", (pid,))}


def number(c: sqlite3.Connection, pid: str, ids: list[str]) -> None:
    c.executemany("UPDATE task SET place = ? WHERE project_id = ? AND id = ?",
                  [(n, pid, tid) for n, tid in enumerate(ids, 1)])


def place_new(c: sqlite3.Connection, pid: str, new: list[str], replaced: list[tuple[str, str]]) -> None:
    """Put the tasks a plan made (`new`, in plan order) into the order. `replaced`: (old id, new id) pairs; the new
    task takes the old one's place. Any other goes after the last task of its item, else before the first task of a
    later item, else to the end. The caller commits."""
    takes: dict[str, str] = {}
    for old, by in replaced:
        takes.setdefault(by, old)
    rows = c.execute("SELECT id, item_id, place, status FROM task WHERE project_id = ?", (pid,)).fetchall()
    item = {r["id"]: r["item_id"] for r in rows}
    olds = {old for old, _ in replaced}  # cancelled by now, and still where the new task goes
    order = [r["id"] for r in sorted((r for r in rows if r["place"] is not None and r["id"] not in new
                                      and (r["status"] not in ("done", "cancelled") or r["id"] in olds)),
                                     key=lambda r: r["place"])]
    keys = _item_keys(c, pid)
    for tid in new:
        if takes.get(tid) in order:
            order.insert(order.index(takes[tid]), tid)
            continue
        same = [n for n, other in enumerate(order) if item[other] == item[tid]]
        later = (n for n, other in enumerate(order)
                 if item[other] in keys and keys[item[other]] > keys[item[tid]])
        order.insert(same[-1] + 1 if same else next(later, len(order)), tid)
    number(c, pid, [tid for tid in order if tid not in olds])


def place_first(c: sqlite3.Connection, pid: str, tid: str) -> None:
    """Put `tid` just before the other open tasks of its item: an item's acceptance test task goes before the code it
    tests. With no such task it goes where a new task would. The caller commits."""
    rows = c.execute(f"SELECT id, item_id FROM task WHERE project_id = ? AND {OPEN} AND place IS NOT NULL AND id != ?"
                     " ORDER BY place", (pid, tid)).fetchall()
    item = c.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()["item_id"]
    at = next((n for n, r in enumerate(rows) if r["item_id"] == item), None)
    if at is None:
        place_new(c, pid, [tid], [])
        return
    ids = [r["id"] for r in rows]
    ids.insert(at, tid)
    number(c, pid, ids)


def number_all(c: sqlite3.Connection) -> None:
    """The first numbering, for a database from before places: milestone, item, then the order the tasks were made."""
    for project in c.execute("SELECT id FROM project").fetchall():
        pid = project["id"]
        keys = _item_keys(c, pid)
        rows = c.execute(f"SELECT id, item_id FROM task WHERE project_id = ? AND {OPEN} ORDER BY rowid", (pid,))
        number(c, pid, [r["id"] for r in sorted((r for r in rows if r["item_id"] in keys),
                                                key=lambda r: keys[r["item_id"]])])
