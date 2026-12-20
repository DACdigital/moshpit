"""Databases made by older schema.sql files, brought up to date by init_db.

tests/fixtures holds schema.sql copies of older versions. Each fixture is stamped with the version
a real database of that time carried, as the migration then has to bring it up to date.
"""
import re
import sqlite3
from pathlib import Path

import pytest

from moshpit import db

FIXTURES = Path(__file__).parent / "fixtures"
OLD_SCHEMAS = {  # fixture file: schema version stamped on such a database
    "schema_v4_before_phase_trigger.sql": 4,
    "schema_v20_before_peak_window.sql": 20,
    "schema_v26_before_po.sql": 26,
}


def _old_db(tmp_path: Path, fixture: str) -> Path:
    path = tmp_path / "db" / "old.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / fixture).read_text())
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version VALUES (?)", (OLD_SCHEMAS[fixture],))
    conn.commit()
    conn.close()
    return path


def _project(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")


def _shape(path: Path) -> dict[str, tuple[set, set]]:
    conn = sqlite3.connect(path)
    out = {}
    for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
        cols = {tuple(r[1:]) for r in conn.execute(f"PRAGMA table_info({name})")}
        checks = {re.sub(r"\s+", " ", m) for m in re.findall(r"CHECK\s*\((?:[^()]|\([^()]*\))*\)", sql)}
        out[name] = (cols, checks)
    conn.close()
    return out


def test_phase_trigger_fits_a_database_made_before_it_was_allowed(tmp_path):
    path = _old_db(tmp_path, "schema_v4_before_phase_trigger.sql")
    conn = db.connect(path)
    _project(conn)
    with pytest.raises(sqlite3.IntegrityError):  # the old CHECK refuses it
        conn.execute("INSERT INTO advisor_trigger (project_id, key, kind, reason, fired_at) VALUES ('p', 'k0', 'phase', 'r', 't')")
    conn.execute("INSERT INTO advisor_trigger (project_id, key, kind, reason, fired_at) VALUES ('p', 'old', 'demand', 'r', 't')")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO advisor_trigger (project_id, key, kind, reason, fired_at) VALUES ('p', 'k1', 'phase', 'r', 't')")
    assert c.execute("SELECT key FROM advisor_trigger WHERE kind = 'demand'").fetchone()["key"] == "old"  # rows are kept
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_v20_database_gets_review_audited_and_run_peak_window(tmp_path):
    path = _old_db(tmp_path, "schema_v20_before_peak_window.sql")
    conn = sqlite3.connect(path)
    assert "audited" not in {r[1] for r in conn.execute("PRAGMA table_info(review_post)")}
    assert "context_peak_window" not in {r[1] for r in conn.execute("PRAGMA table_info(run)")}
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert "audited" in {r["name"] for r in c.execute("PRAGMA table_info(review_post)")}
    assert "context_peak_window" in {r["name"] for r in c.execute("PRAGMA table_info(run)")}
    c.execute("UPDATE run SET context_peak_window = 1 WHERE 0")  # the column is usable
    c.execute("UPDATE review_post SET audited = 1 WHERE 0")


def test_v26_database_gets_the_po_approval_mode_and_keeps_its_rows(tmp_path):
    path = _old_db(tmp_path, "schema_v26_before_po.sql")
    conn = db.connect(path)
    _project(conn)
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
                 " VALUES ('p', 'AP-1', 'u1', 'question', 'Q', 'lead', 'lead', 't')")
    with pytest.raises(sqlite3.IntegrityError):  # the v26 CHECKs refuse po
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, decider_kind, created_at)"
                     " VALUES ('p', 'AP-2', 'u2', 'question', 'Q', 'lead', 'po', 'po', 't')")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    kept = c.execute("SELECT mode, status FROM approval WHERE id = 'AP-1'").fetchone()
    assert tuple(kept) == ("lead", "open")  # the widening kept the row
    c.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, decider_kind, created_at)"
              " VALUES ('p', 'AP-2', 'u2', 'question', 'Q', 'lead', 'po', 'po', 't')")  # the new CHECK accepts po
    c.execute("UPDATE approval SET decider_kind = 'po' WHERE id = 'AP-1'")
    c.commit()


@pytest.mark.parametrize("fixture", sorted(OLD_SCHEMAS))
def test_an_old_database_matches_a_fresh_one_after_init(tmp_path, fixture):
    path = _old_db(tmp_path, fixture)
    db.init_db(path)
    fresh = tmp_path / "db" / "fresh.db"
    db.init_db(fresh)
    old, new = _shape(path), _shape(fresh)
    for table, (cols, checks) in new.items():
        assert table in old, table
        assert old[table][0] == cols, f"{table} columns"
        assert old[table][1] == checks, f"{table} CHECK"
