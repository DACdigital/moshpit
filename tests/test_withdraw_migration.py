"""MOSH-70: a v15 database gets the approval status `withdrawn`."""

import sqlite3

import pytest

from moshpit import db

INSERT = ("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, status, created_at)"
          " VALUES ('p', '{id}', 'u-{id}', 'stuck', 'T', 'human', 'human', '{status}', 't')")


def test_v15_database_gets_the_withdrawn_status(tmp_path):
    path = tmp_path / "v15.db"
    db.init_db(path)
    conn = db.connect(path)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'approval'").fetchone()[0]
    assert ",'withdrawn'" in sql
    conn.executescript("DROP TABLE approval; " + sql.replace(",'withdrawn'", "") + ";")  # the v15 CHECK
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (15)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute(INSERT.format(id="AP-1", status="rejected"))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(INSERT.format(id="AP-2", status="withdrawn"))
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT status FROM approval WHERE id = 'AP-1'").fetchone()["status"] == "rejected"
    c.execute(INSERT.format(id="AP-2", status="withdrawn"))
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
