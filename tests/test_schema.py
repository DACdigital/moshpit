import sqlite3

import pytest

from moshpit import audit, db

TABLES = {
    "user", "project", "phase", "role", "agent", "rule_set", "gate_rule", "task", "run",
    "run_event", "approval", "audit_event", "usage_record", "brief_section", "design_comment",
    "schema_version", "counter",
}


def test_init_creates_all_tables_and_version(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    assert conn.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_init_is_idempotent(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    db.init_db(path)
    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*) c FROM schema_version").fetchone()["c"] == 1


def test_v2_database_is_migrated_to_v3(tmp_path):
    path = tmp_path / "db" / "old.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version VALUES (2);
        CREATE TABLE project (id TEXT PRIMARY KEY, uid TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
          repo_path TEXT NOT NULL, current_phase TEXT, test_command TEXT, created_at TEXT NOT NULL);
        CREATE TABLE design_version (project_id TEXT NOT NULL, version INTEGER NOT NULL,
          accepted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, PRIMARY KEY (project_id, version));
        CREATE TABLE brief_section (project_id TEXT NOT NULL, section TEXT NOT NULL CHECK (section IN ('vision')),
          uid TEXT NOT NULL UNIQUE, complete INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
          created_at TEXT NOT NULL, PRIMARY KEY (project_id, section));
        INSERT INTO project VALUES ('p', 'u', 'P', '/r', 'intake', NULL, 't');
        INSERT INTO brief_section VALUES ('p', 'vision', 'u1', 1, 't', 't');
    """)
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT share FROM project").fetchone()["share"] == 1
    row = c.execute("SELECT * FROM brief_section").fetchone()
    assert row["section"] == "vision" and row["doc"] == "brief" and row["complete"] == 1
    c.execute("INSERT INTO brief_section (project_id, section, doc, uid, updated_at, created_at)"
              " VALUES ('p', 'goal', 'brief', 'u2', 't', 't')")  # the old section check is gone
    assert "feasibility" in {r["name"] for r in c.execute("PRAGMA table_info(design_version)")}
    assert c.execute("SELECT COUNT(*) n FROM discovery").fetchone()["n"] == 0


def test_newer_schema_is_refused(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO schema_version VALUES (?)", (db.SCHEMA_VERSION + 1,))  # one newer than the code knows
    conn.commit()
    with pytest.raises(RuntimeError, match="newer"):
        db.init_db(path)


def test_audit_is_append_only(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    audit.record(conn, None, "did", "thing", "X-1")
    conn.commit()
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE audit_event SET action = 'x'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM audit_event")


def test_uid_is_sortable_26_chars():
    a = db.new_uid()
    assert len(a) == 26
    from tests.waiting import until
    # a uid made in a later millisecond sorts after `a`; poll until one is
    until(lambda: db.new_uid() > a, "a later uid sorts after the first")


def test_next_id_counts_per_project(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    for p in ("a", "b"):
        conn.execute(
            "INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?,?,?,?,?)",
            (p, db.new_uid(), p, "/x", db.now()),
        )
    assert [db.next_id(conn, "a", "task") for _ in range(3)] == [1, 2, 3]
    assert db.next_id(conn, "b", "task") == 1


FORGE_COLUMNS = {"pr_number": "INTEGER", "pr_url": "TEXT", "forge_state": "TEXT", "forge_error": "TEXT",
                 "forge_claimed_at": "TEXT"}


def test_schema_version_is_54():
    assert db.SCHEMA_VERSION == 54


def test_v39_database_gets_the_merge_way_and_its_tasks_merge_here(tmp_path):
    path = tmp_path / "db" / "v39.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("ALTER TABLE task DROP COLUMN merges_on_github")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version (version) VALUES (39)")
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at)"
              " VALUES ('p', 'T-1', 'u1', 'build', 'x', 'task/T-1', 'h', 't')")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT merges_on_github FROM task").fetchone()[0] == 0


def test_v25_database_gets_the_start_queue_and_keeps_its_data(tmp_path):
    path = tmp_path / "db" / "v25.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("DROP TABLE start_queue")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version (version) VALUES (25)")
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) n FROM start_queue").fetchone()["n"] == 0
    assert c.execute("SELECT name FROM project WHERE id = 'p'").fetchone()["name"] == "P"


def test_v24_database_gets_lead_silent_off_and_keeps_its_discovery_row(tmp_path):
    path = tmp_path / "db" / "v24.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("ALTER TABLE discovery DROP COLUMN lead_silent")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (24)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO discovery (project_id, stage, updated_at) VALUES ('p', 'ready', 't')")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    row = c.execute("SELECT * FROM discovery WHERE project_id = 'p'").fetchone()
    assert row["stage"] == "ready" and row["lead_silent"] == 0
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_v20_database_gets_the_forge_columns_and_keeps_its_tasks(tmp_path):
    path = tmp_path / "db" / "v20.db"
    db.init_db(path)
    conn = db.connect(path)
    for col in FORGE_COLUMNS:  # the v20 task table had none of them
        conn.execute(f"ALTER TABLE task DROP COLUMN {col}")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (20)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at)"
                 " VALUES ('p', 'T-1', 'tu', 'x', 'Old task', 'task/T-1', 'm', 't')")
    conn.commit()
    assert not set(FORGE_COLUMNS) & {r["name"] for r in conn.execute("PRAGMA table_info(task)")}
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    types = {r["name"]: r["type"] for r in c.execute("PRAGMA table_info(task)")}
    assert {k: types.get(k) for k in FORGE_COLUMNS} == FORGE_COLUMNS
    row = c.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone()
    assert row["title"] == "Old task" and all(row[k] is None for k in FORGE_COLUMNS)
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_v45_database_takes_a_scenario_change_gate_and_rule(tmp_path):
    path = tmp_path / "db" / "v45.db"
    db.init_db(path)
    conn = db.connect(path)
    for table in ("approval", "gate_rule"):  # put back the v45 CHECK
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        conn.executescript(f"DROP TABLE {table}; " + sql.replace(",'scenario_change')", ")") + ";")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (45)")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    c.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
              " VALUES ('p', 'AP-1', 'a1', 'scenario_change', 'x', 'human', 'human', 't')")
    c.execute("INSERT INTO gate_rule (project_id, uid, gate, mode, level, created_at)"
              " VALUES ('p', 'g1', 'scenario_change', 'human', 4, 't')")


def test_v3_database_gets_the_question_and_proposal_gates(tmp_path):
    path = tmp_path / "db" / "v3.db"
    db.init_db(path)
    conn = db.connect(path)
    old = "'phase','spec','risky','merge','budget','stuck','role')"
    for table in ("approval", "gate_rule"):  # put back the v3 CHECK
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        conn.executescript(f"DROP TABLE {table}; " + sql.replace("'phase','spec','risky','merge','budget','stuck','role',"
                                                                  "'question','proposal','dependency','scenario_change')", old) + ";")
    conn.execute("DROP TABLE advisor_trigger")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (3)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
                 " VALUES ('p', 'AP-1', 'a1', 'stuck', 'Old', 'human', 'human', 't')")
    conn.execute("INSERT INTO gate_rule (project_id, uid, gate, mode, level, created_at)"
                 " VALUES ('p', 'g1', 'merge', 'human', 4, 't')")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
                     " VALUES ('p', 'AP-2', 'a2', 'question', 'Q', 'human', 'human', 't')")
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT title FROM approval WHERE id = 'AP-1'").fetchone()["title"] == "Old"
    assert c.execute("SELECT COUNT(*) n FROM gate_rule").fetchone()["n"] == 1
    for gate in ("question", "proposal"):
        c.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
                  f" VALUES ('p', 'AP-{gate}', 'u-{gate}', '{gate}', 'Q', 'human', 'human', 't')")
        c.execute("INSERT INTO gate_rule (project_id, uid, gate, mode, level, created_at)"
                  f" VALUES ('p', 'g-{gate}', '{gate}', 'human', 4, 't')")
    assert c.execute("SELECT COUNT(*) n FROM advisor_trigger").fetchone()["n"] == 0
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_v4_database_gets_mcp_decider_draft_answer_and_the_setting(tmp_path):
    path = tmp_path / "db" / "v4.db"
    db.init_db(path)
    conn = db.connect(path)
    for table, edits in (("approval", [(",'mcp')", ")"), ("  draft_answer TEXT,\n", "")]),
                         ("audit_event", [(",'mcp')", ")")])):  # put back the v4 tables
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        for old, new in edits:
            sql = sql.replace(old, new)
        conn.executescript(f"DROP TABLE {table}; {sql};")
    conn.execute("ALTER TABLE project DROP COLUMN mcp_can_decide")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (4)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, decider_kind, created_at)"
                 " VALUES ('p', 'AP-1', 'a1', 'merge', 'Old', 'human', 'human', 'human', 't')")
    audit.record(conn, "p", "old event", "thing", "X-1")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        audit.record(conn, "p", "x", "thing", "X-2", actor_type="mcp")
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT mcp_can_decide FROM project").fetchone()[0] == 0
    row = c.execute("SELECT * FROM approval").fetchone()
    assert row["title"] == "Old" and row["draft_answer"] is None
    c.execute("UPDATE approval SET decider_kind = 'mcp', draft_answer = '{}'")
    audit.record(c, "p", "new event", "thing", "X-3", actor_type="mcp", actor_id="caller")
    assert [r["action"] for r in c.execute("SELECT action FROM audit_event ORDER BY id")] == ["old event", "new event"]
    with pytest.raises(sqlite3.DatabaseError):  # the append-only triggers came back
        c.execute("UPDATE audit_event SET action = 'x'")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM audit_event")
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


# a v15 database gets the approval status `withdrawn`.
WITHDRAW_INSERT = ("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, status, created_at)"
          " VALUES ('p', '{id}', 'u-{id}', 'stuck', 'T', 'human', 'human', '{status}', 't')")


def test_v21_database_gets_the_gates_uncommitted_column(tmp_path):
    path = tmp_path / "db" / "v21.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("ALTER TABLE project DROP COLUMN gates_uncommitted")  # a v21 project table
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (21)")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    assert "gates_uncommitted" in {r["name"] for r in c.execute("PRAGMA table_info(project)")}
    c.close()


def test_v15_database_gets_the_withdrawn_status(tmp_path):
    path = tmp_path / "db" / "v15.db"
    db.init_db(path)
    conn = db.connect(path)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'approval'").fetchone()[0]
    assert ",'withdrawn'" in sql
    conn.executescript("DROP TABLE approval; " + sql.replace(",'withdrawn'", "") + ";")  # the v15 CHECK
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (15)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute(WITHDRAW_INSERT.format(id="AP-1", status="rejected"))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(WITHDRAW_INSERT.format(id="AP-2", status="withdrawn"))
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT status FROM approval WHERE id = 'AP-1'").fetchone()["status"] == "rejected"
    c.execute(WITHDRAW_INSERT.format(id="AP-2", status="withdrawn"))
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_v26_database_gets_lead_at_and_keeps_its_open_question(tmp_path):
    path = tmp_path / "db" / "v26.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("ALTER TABLE approval DROP COLUMN lead_at")  # a v26 question table: no lead time column yet
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (26)")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, status,"
                 " escalated, created_at) VALUES ('p', 'AP-1', 'u-AP-1', 'question', 'T', 'human', 'lead', 'open', 0,"
                 " 't')")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    types = {r["name"]: r["type"] for r in c.execute("PRAGMA table_info(approval)")}
    assert types.get("lead_at") == "TEXT"
    row = c.execute("SELECT mode, status, escalated, lead_at FROM approval WHERE id = 'AP-1'").fetchone()
    assert tuple(row) == ("lead", "open", 0, None)  # the old question is kept as it was, with no lead time to age from
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION
    c.close()


def test_a_database_at_48_gets_the_scenario_changes(tmp_path):
    path = tmp_path / "db" / "v48.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("DROP TABLE scenario_change")  # main's 48 has no such table
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version (version) VALUES (48)")
    c.commit()
    c.close()
    db.init_db(path)
    assert db.connect(path).execute("SELECT COUNT(*) FROM scenario_change").fetchone()[0] == 0
