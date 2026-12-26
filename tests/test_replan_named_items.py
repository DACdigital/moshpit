"""Which roadmap items a replan note names (`replan.named_items`): the lead's note opens exactly the items it names
by their exact id, so a note about R-1 does not take R-10 or R-11, and XR-1 or R-1-b does not take R-1. A note that
names none, an empty note and None leave every item of the project open. The named ones come in roadmap order, and
items of another project are never given."""

import pytest

from moshpit import db
from moshpit.flow import replan


@pytest.fixture
def conn(tmp_path):
    """A database with the schema and one project, as the server leaves it."""
    path = tmp_path / "api.db"
    db.init_db(path)
    c = db.connect(path)
    add_project(c, "demo")
    try:
        yield c
    finally:
        c.close()


def add_project(conn, pid):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?,?,?,?,?)",
                 (pid, db.new_uid(), pid, "repo", db.now()))
    conn.commit()


def add_items(conn, pid, *ids):
    """Roadmap items in the order given; `named_items` reads them in that order (rowid)."""
    for n, item in enumerate(ids, 1):
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?,?,?,?,?,?)", (pid, item, "M1", f"Item {item}", n, f"docs/{item}.md"))
    conn.commit()


@pytest.mark.parametrize("note, expected", [
    ("Fix R-1", ["R-1"]),                    # a note with R-1 does not take R-10 or R-11
    ("Fix R-10", ["R-10"]),                  # and R-1 is not taken by a note that names R-10
    ("XR-1 and R-1-b need R-2", ["R-2"]),    # XR-1 and R-1-b do not take R-1
    ("Do R-2.", ["R-2"]),                    # a dot after the id still names it
    ("See (R-2)", ["R-2"]),                  # brackets around the id still name it
], ids=["names-r-1", "names-r-10", "longer-ids-around", "dot-after", "brackets-around"])
def test_a_note_takes_exactly_the_ids_it_names(conn, note, expected):
    add_items(conn, "demo", "R-1", "R-2", "R-10", "R-11")
    assert replan.named_items(conn, "demo", note) == expected


def test_two_named_items_come_in_roadmap_order(conn):
    add_items(conn, "demo", "R-1", "R-2", "R-3")
    assert replan.named_items(conn, "demo", "R-3 before R-1") == ["R-1", "R-3"]


@pytest.mark.parametrize("note", ["Make it cheaper", "", None], ids=["no-id-named", "empty", "none"])
def test_a_note_that_names_no_item_leaves_every_item_open(conn, note):
    add_items(conn, "demo", "R-1", "R-2", "R-3")
    assert replan.named_items(conn, "demo", note) == ["R-1", "R-2", "R-3"]


def test_items_of_another_project_are_never_given(conn):
    add_project(conn, "other")
    add_items(conn, "demo", "R-1", "R-2")
    add_items(conn, "other", "R-1", "R-9")  # the same id in another project: still not given
    assert replan.named_items(conn, "demo", "Fix R-1 and R-9") == ["R-1"]