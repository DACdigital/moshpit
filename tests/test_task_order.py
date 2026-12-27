"""The one order of the open tasks: a place per task, given when a plan is written and kept by later plans."""

from moshpit.db import init_db
from moshpit.flow import order, plan
from tests.test_safe_spec_writers import project  # noqa: F401  (a fixture)


def doc(*milestones):
    """doc(("M1", ("R-1", "a", "b")), ...): items with their task titles. A title "new<old" replaces the task `old`; "new<a+b" replaces both."""
    def task(n, title):
        title, _, old = title.partition("<")
        return {"title": title, "owns": [f"{title}.py"], "covers": str(n), **({"replaces": old.split("+")} if old else {})}

    def item(iid, titles):  # one numbered criterion per task: a plan must cover each exactly once
        spec = "\n".join(f"{n}. It does thing {n}." for n in range(1, len(titles) + 1))
        return {"id": iid, "title": iid, "spec": spec, "tasks": [task(n, t) for n, t in enumerate(titles, 1)]}
    return {"milestones": [{"id": mid, "name": mid, "items": [item(iid, titles) for iid, *titles in items]}
                           for mid, *items in milestones]}

def write(conn, project, *milestones):
    plan.write_plan(conn, None, project, doc(*milestones), agent_id=None)


def titles(conn):
    by_id = dict(conn.execute("SELECT id, title FROM task WHERE project_id = 'demo'").fetchall())
    return [by_id[tid] for tid in order.open_order(conn, "demo")]


def tid(conn, title):
    return conn.execute("SELECT id FROM task WHERE project_id = 'demo' AND title = ?", (title,)).fetchone()[0]


def places(conn):
    return dict(conn.execute("SELECT title, place FROM task WHERE project_id = 'demo'").fetchall())


def loose(conn, place=None):
    """A task made outside a plan: it is in no roadmap item."""
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at, place)"
                 " VALUES ('demo', 'T-9', 'u9', 'build', 'loose', 'task/T-9', 't', 't', ?)", (place,))
    conn.commit()


def test_a_first_plan_numbers_the_tasks_in_roadmap_order(conn, project):
    write(conn, project, ("M1", ("R-1", "a", "b"), ("R-2", "c")), ("M2", ("R-3", "d")))
    assert places(conn) == {"a": 1, "b": 2, "c": 3, "d": 4}


def test_a_new_task_goes_after_the_last_open_task_of_its_item(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c")))
    write(conn, project, ("M1", ("R-1", "a", "b"), ("R-2", "c")))
    assert titles(conn) == ["a", "b", "c"]


def test_the_first_task_of_a_new_item_goes_before_the_next_item(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-3", "c")))
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "b"), ("R-3", "c")))
    assert titles(conn) == ["a", "b", "c"]


def test_the_task_of_a_new_last_item_goes_to_the_end(conn, project):
    write(conn, project, ("M1", ("R-1", "a")), ("M2", ("R-3", "b")))
    write(conn, project, ("M1", ("R-1", "a")), ("M2", ("R-3", "b"), ("R-4", "c")))
    assert titles(conn) == ["a", "b", "c"]


def test_a_later_plan_keeps_the_places_a_person_set(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c")))
    conn.execute("UPDATE task SET place = 3 - place WHERE project_id = 'demo'")  # c above a
    conn.commit()
    write(conn, project, ("M1", ("R-1", "a", "b"), ("R-2", "c")))
    assert titles(conn) == ["c", "a", "b"]


def test_a_task_that_replaces_another_takes_its_place(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c"), ("R-3", "d")))
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", f"c2<{tid(conn, 'c')}", "c3"), ("R-3", "d")))
    assert titles(conn) == ["a", "c2", "c3", "d"]
    assert [places(conn)[t] for t in titles(conn)] == [1, 2, 3, 4]


def test_a_replacement_keeps_a_place_that_a_person_gave_the_old_task(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c", "e"), ("R-3", "d")))
    conn.execute("UPDATE task SET place = 0 WHERE title = 'c'")  # a person put it above the other items
    conn.commit()
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", f"c2<{tid(conn, 'c')}", "e"), ("R-3", "d")))
    assert titles(conn) == ["c2", "a", "e", "d"]


def test_an_upgrade_numbers_only_open_tasks_of_the_roadmap(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "b", "old")))
    conn.execute("UPDATE task SET status = 'done' WHERE title = 'old'")
    loose(conn)
    conn.execute("UPDATE roadmap_item SET position = 1 - position")  # R-2 now stands first
    conn.execute("ALTER TABLE task DROP COLUMN place")  # a database of schema 37
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (37)")
    conn.commit()
    init_db(conn.execute("PRAGMA database_list").fetchone()["file"])
    assert places(conn) == {"a": 2, "b": 1, "old": None, "loose": None}
    assert titles(conn) == ["b", "a", "loose"]  # a task without a place goes last


def test_one_task_that_replaces_two_takes_the_place_of_the_first_named(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c", "e", "d")))
    both = f"c2<{tid(conn, 'c')}+{tid(conn, 'd')}"
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", both, "e")))
    assert titles(conn) == ["a", "c2", "e"]


def test_a_replacement_named_by_a_task_the_plan_already_has_keeps_the_order(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "b", "c")))
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", f"b<{tid(conn, 'c')}", "c2")))  # b is not new: it keeps its place
    assert titles(conn) == ["a", "b", "c2"]


def test_a_plan_after_a_task_was_made_outside_a_plan(conn, project):
    write(conn, project, ("M1", ("R-1", "a")))
    loose(conn)
    write(conn, project, ("M1", ("R-1", "a", "b")))
    assert titles(conn) == ["a", "b", "loose"]


def test_a_done_task_takes_no_place_from_the_open_ones(conn, project):
    write(conn, project, ("M1", ("R-1", "a", "b", "c")))
    conn.execute("UPDATE task SET status = 'done' WHERE title = 'a'")
    conn.commit()
    write(conn, project, ("M1", ("R-1", "a", "b", "c", "d")))
    assert [places(conn)[t] for t in ("b", "c", "d")] == [1, 2, 3]


def test_a_plan_goes_past_a_placed_task_that_is_in_no_item(conn, project):
    write(conn, project, ("M1", ("R-1", "a")))
    loose(conn, place=0)  # a person moved it to the top
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "b")))
    assert titles(conn) == ["loose", "a", "b"]


def test_a_later_upgrade_keeps_the_places(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c")))
    conn.execute("UPDATE task SET place = 3 - place WHERE project_id = 'demo'")  # a person put c above a
    conn.execute("ALTER TABLE project DROP COLUMN order_version")  # a database of schema 38
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (38)")
    conn.commit()
    init_db(conn.execute("PRAGMA database_list").fetchone()["file"])
    assert titles(conn) == ["c", "a"]


def test_a_test_task_of_an_item_with_no_open_task_goes_where_a_new_task_would(conn, project):
    write(conn, project, ("M1", ("R-1", "a"), ("R-2", "c")))
    conn.execute("UPDATE task SET status = 'done' WHERE title = 'a'")
    conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, branch, created_by, created_at)"
                 " VALUES ('demo', 'T-9', 'u9', 'R-1', 'build', 'test', 'task/T-9', 't', 't')")
    order.place_first(conn, "demo", "T-9")
    assert titles(conn) == ["test", "c"]
