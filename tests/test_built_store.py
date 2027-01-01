"""The store of "What's built": lines a reader read off main, and the words of a person about them.

Rows are append-only: a correction replaces a line in the view, never in the table. A reader's text is scrubbed
before it is stored; a person's words are stored as written. The fixture is the schema.sql of the commit before
the table, stamped with the version that commit had: a database made from it upgrades through init_db and keeps
its rows.
"""

import sqlite3
from pathlib import Path

import pytest

from moshpit import built_store, db

FIXTURES = Path(__file__).parent / "fixtures"
SHA = "abc1234"


def _conn(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    for pid in ("p", "q"):
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at)"
                     " VALUES (?, ?, 'P', '/r', 't')", (pid, f"u-{pid}"))
    return conn


def _fake_key() -> str:
    """A GitHub-token shape joined from parts: this file holds no whole key, only the shapes privacy.py names."""
    return "gh" + "p_" + "k9" * 16


def _fake_run() -> str:
    """A long letter-and-digit run: only safe_text with secrets on hides it."""
    return "z4" * 16


def test_a_stored_line_reads_back_with_its_fields(tmp_path):
    conn = _conn(tmp_path)
    stored = built_store.add_line(conn, "p", "Payments", "the checkout page works", "reader", SHA)
    assert stored["id"] == "L-1"
    assert stored["area"] == "Payments"
    assert stored["text"] == "the checkout page works"
    assert stored["author"] == "reader"
    assert stored["commit_sha"] == SHA
    assert stored["corrects"] is None
    assert stored["created_at"]
    assert built_store.lines(conn, "p") == [{"area": "Payments", "lines": [stored]}]


def test_lines_come_grouped_by_area_in_the_order_the_areas_first_appear(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    built_store.add_line(conn, "p", "Sign-in", "the phone code arrives", "reader", SHA)
    built_store.add_line(conn, "p", "Payments", "a refund page works", "reader", SHA)
    groups = built_store.lines(conn, "p")
    assert [g["area"] for g in groups] == ["Payments", "Sign-in"]
    assert [ln["id"] for ln in groups[0]["lines"]] == ["L-1", "L-3"]
    assert [ln["id"] for ln in groups[1]["lines"]] == ["L-2"]


def test_another_projects_lines_are_not_read(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout pays in zloty", "reader", SHA)
    built_store.add_line(conn, "q", "Payments", "the checkout pays in euro", "reader", SHA)
    assert [ln["text"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == ["the checkout pays in zloty"]
    assert [ln["id"] for g in built_store.lines(conn, "q") for ln in g["lines"]] == ["L-1"]  # ids count per project


def test_a_correction_replaces_the_line_in_the_view_and_keeps_the_row(tmp_path):
    conn = _conn(tmp_path)
    reader = built_store.add_line(conn, "p", "Payments", "the checkout page is broken", "reader", SHA)
    person = built_store.correct(conn, "p", reader["id"], "the checkout page works, fixed in the refund task")
    assert person["author"] == "person"
    assert person["corrects"] == reader["id"]
    assert person["area"] == "Payments"  # the correction stays in the area of the line it names
    assert person["commit_sha"] == SHA  # and names the commit the line was read from
    view = built_store.lines(conn, "p")
    assert [ln["text"] for ln in view[0]["lines"]] == ["the checkout page works, fixed in the refund task"]
    rows = conn.execute("SELECT author, text FROM built_line WHERE project_id = 'p' ORDER BY rowid").fetchall()
    assert [(r["author"], r["text"]) for r in rows] == [  # both rows stay, the old text untouched
        ("reader", "the checkout page is broken"),
        ("person", "the checkout page works, fixed in the refund task"),
    ]


def test_a_correction_does_not_move_the_area_of_its_line(tmp_path):
    """Areas Payments, Sign-in: correcting the only Payments line keeps Payments first, not Sign-in, Payments."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    built_store.add_line(conn, "p", "Sign-in", "the phone code arrives", "reader", SHA)
    built_store.correct(conn, "p", "L-1", "the checkout works, after the refund fix")
    groups = built_store.lines(conn, "p")
    assert [g["area"] for g in groups] == ["Payments", "Sign-in"]
    assert [ln["id"] for ln in groups[0]["lines"]] == ["L-3"]
    assert [ln["id"] for ln in groups[1]["lines"]] == ["L-2"]


def test_a_correction_sits_where_the_line_it_names_stood(tmp_path):
    """One area of two lines: the correction takes the place of the line it names, not the end of the area."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    built_store.add_line(conn, "p", "Payments", "the refund page works", "reader", SHA)
    built_store.correct(conn, "p", "L-1", "the checkout works, after the refund fix")
    groups = built_store.lines(conn, "p")
    assert [g["area"] for g in groups] == ["Payments"]
    assert [ln["id"] for ln in groups[0]["lines"]] == ["L-3", "L-2"]


def test_a_chain_of_corrections_ends_at_the_first_line(tmp_path):
    """Correcting L-3, which corrects L-1, shows L-4 where L-1 stood."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    built_store.add_line(conn, "p", "Sign-in", "the phone code arrives", "reader", SHA)
    built_store.correct(conn, "p", "L-1", "the checkout works, after the refund fix")
    built_store.correct(conn, "p", "L-3", "the checkout works, verified by hand")
    groups = built_store.lines(conn, "p")
    assert [g["area"] for g in groups] == ["Payments", "Sign-in"]
    assert [ln["id"] for ln in groups[0]["lines"]] == ["L-4"]
    assert [ln["id"] for ln in groups[1]["lines"]] == ["L-2"]


def test_a_reader_line_is_scrubbed_before_it_is_stored(tmp_path):
    """safe_text hides the key's long run and its ghp_ prefix as two markers, and the bare run as one."""
    conn = _conn(tmp_path)
    line = f"the deploy printed {_fake_key()} and wrote {_fake_run()} to the log"
    stored = built_store.add_line(conn, "p", "Deploy", line, "reader", SHA)
    assert stored["text"] == "the deploy printed <secret><secret> and wrote <secret> to the log"


def test_a_reader_area_is_scrubbed_before_it_is_stored(tmp_path):
    """The area of a reader line is scrubbed too."""
    conn = _conn(tmp_path)
    stored = built_store.add_line(conn, "p", f"Deploy {_fake_key()}", "the deploy works", "reader", SHA)
    assert stored["area"] == "Deploy <secret><secret>"
    row = conn.execute("SELECT area FROM built_line WHERE project_id = 'p'").fetchone()
    assert row["area"] == "Deploy <secret><secret>"


def test_a_reader_correction_compares_the_scrubbed_area(tmp_path):
    """A different fake key scrubs to the same area, so the correction names it; the raw areas differ."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", f"Deploy {_fake_key()}", "the deploy works", "reader", SHA)
    other = "gh" + "p_" + "k8" * 16  # a second fake key, built from parts
    line = built_store.add_line(conn, "p", f"Deploy {other}", "the deploy works, verified", "reader", SHA,
                                corrects="L-1")
    assert line["area"] == "Deploy <secret><secret>"
    assert [ln["id"] for ln in built_store.lines(conn, "p")[0]["lines"]] == ["L-2"]


def test_a_person_line_is_stored_as_written(tmp_path):
    conn = _conn(tmp_path)
    line = f"the deploy printed {_fake_key()} and I checked it myself"
    stored = built_store.add_line(conn, "p", "Deploy", line, "person", SHA)
    assert stored["text"] == line


def test_corrects_naming_a_line_of_another_area_is_refused(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    with pytest.raises(ValueError, match="is in area Payments, not Sign-in"):
        built_store.add_line(conn, "p", "Sign-in", "the phone code arrives", "reader", SHA, corrects="L-1")
    assert [ln["text"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == ["the checkout works"]


def test_corrects_naming_a_line_of_another_project_is_refused(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "q", "Payments", "the checkout pays in euro", "reader", SHA)
    with pytest.raises(ValueError, match="no line L-1 in this project"):
        built_store.add_line(conn, "p", "Payments", "the checkout pays in zloty", "reader", SHA, corrects="L-1")


def test_corrects_naming_a_line_that_is_not_stored_is_refused(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="no line L-99 in this project"):
        built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA, corrects="L-99")


def test_a_reader_may_not_correct_a_person_line(tmp_path):
    """A person's lines must stay: a reader's correction of one is refused before anything is written."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works, checked by hand", "person", SHA)
    with pytest.raises(ValueError, match="a reader cannot correct a person's line L-1"):
        built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA, corrects="L-1")
    assert [ln["text"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == [
        "the checkout works, checked by hand"]


def test_a_person_may_correct_a_person_line(tmp_path):
    """The control for the refusal above: only a reader correcting a person's line is refused."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works, checked by hand", "person", SHA)
    line = built_store.add_line(conn, "p", "Payments", "the checkout works, checked again by hand", "person",
                                SHA, corrects="L-1")
    assert line["corrects"] == "L-1"
    assert [ln["id"] for ln in built_store.lines(conn, "p")[0]["lines"]] == ["L-2"]


def test_a_second_correction_row_naming_one_line_is_refused(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout page is broken", "reader", SHA)
    built_store.add_line(conn, "p", "Payments", "it works now", "person", SHA, corrects="L-1")
    with pytest.raises(ValueError, match="line L-1 is already corrected"):
        built_store.add_line(conn, "p", "Payments", "it works, I checked twice", "person", SHA, corrects="L-1")
    assert [ln["id"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == ["L-2"]


def test_correct_naming_an_unknown_line_is_refused(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="no line L-99 in this project"):
        built_store.correct(conn, "p", "L-99", "the checkout works")


def test_correct_naming_a_line_of_another_project_is_refused(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "q", "Payments", "the checkout pays in euro", "reader", SHA)
    with pytest.raises(ValueError, match="no line L-1 in this project"):
        built_store.correct(conn, "p", "L-1", "the checkout pays in zloty")


def test_correcting_the_same_line_twice_is_refused(tmp_path):
    """Correcting L-1 twice must not show both corrections side by side."""
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout page is broken", "reader", SHA)
    built_store.correct(conn, "p", "L-1", "it works now")
    with pytest.raises(ValueError, match="line L-1 is already corrected"):
        built_store.correct(conn, "p", "L-1", "it works, I checked twice")
    assert [ln["text"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == ["it works now"]


def test_the_author_check_refuses_another_author(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        built_store.add_line(conn, "p", "Payments", "a guess of a model", "model", SHA)


def test_a_line_naming_a_project_that_does_not_exist_is_refused(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        built_store.add_line(conn, "ghost", "Payments", "a line with no project", "person", SHA)


def test_a_second_row_with_one_id_is_refused(tmp_path):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO built_line (project_id, id, area, text, author, commit_sha, corrects, created_at)"
                     " VALUES ('p', 'L-1', 'Sign-in', 'a second L-1', 'person', ?, NULL, 't')", (SHA,))


def test_a_database_from_before_the_table_upgrades_and_keeps_its_rows(tmp_path):
    path = tmp_path / "db" / "old.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / "schema_v52_before_built_line.sql").read_text())
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version VALUES (52)")  # the version the fixture's commit had
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    assert "built_line" in {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert conn.execute("SELECT name FROM project WHERE id = 'p'").fetchone()["name"] == "P"
    assert conn.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    built_store.add_line(conn, "p", "Payments", "the checkout works", "reader", SHA)
    assert [ln["text"] for g in built_store.lines(conn, "p") for ln in g["lines"]] == ["the checkout works"]

def test_an_offer_belongs_to_its_project(tmp_path):
    conn = _conn(tmp_path)
    for pid in ("p", "q"):  # both lines are L-1
        built_store.add_line(conn, pid, "Payments", "mine", "person", SHA)
        assert built_store.offer(conn, pid, "Payments", "L-1", "theirs", SHA)
    assert built_store.offer(conn, "p", "Payments", "L-1", "newer", SHA)  # replaces p's offer, not q's
    theirs = built_store.offers(conn, "q")["L-1"]
    assert theirs["text"] == "theirs"
    assert built_store.decide(conn, "p", theirs["id"], True) is None
    assert built_store.decide(conn, "q", theirs["id"], False) == "L-1"
    assert built_store.offer(conn, "p", "Payments", "L-1", "theirs", SHA)  # only q declined it
    assert built_store.offers(conn, "p")["L-1"]["text"] == "theirs"


@pytest.mark.parametrize("newest", ["mine", "declined"])
def test_a_newer_word_that_is_no_offer_closes_the_open_one(tmp_path, newest):
    conn = _conn(tmp_path)
    built_store.add_line(conn, "p", "Payments", "mine", "person", SHA)
    built_store.offer(conn, "p", "Payments", "L-1", "declined", SHA)
    built_store.decide(conn, "p", built_store.offers(conn, "p")["L-1"]["id"], False)
    built_store.offer(conn, "p", "Payments", "L-1", "theirs", SHA)
    assert built_store.offer(conn, "p", "Payments", "L-1", newest, SHA) is False  # a person's line, nothing stored
    assert built_store.offers(conn, "p") == {}
