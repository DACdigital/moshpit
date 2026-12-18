"""Context use is stored and shown as absolute tokens with the window size, next to the fraction."""

from moshpit import db
from tests.test_run_api import api  # noqa: F401  (fixture)

RUN = ("INSERT INTO run (project_id, id, uid, agent_id, mode, status, context_used, context_peak, context_tokens,"
       " context_peak_tokens, context_window, started_at, created_at)"
       " VALUES ('demo', '{id}', 'u-{id}', 'A-05', 'build', 'finished', {used}, {peak}, {tokens}, {peak_tokens},"
       " {window}, 't', 't')")


def add_run(api, rid, used, peak, tokens, peak_tokens, window):  # noqa: F811
    c = db.connect(api.app.state.db_path)
    c.execute(RUN.format(id=rid, used=used, peak=peak, tokens=tokens, peak_tokens=peak_tokens, window=window))
    c.commit()
    c.close()


def test_migration_from_v19_adds_the_columns_and_keeps_old_rows(tmp_path):
    path = tmp_path / "v19.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, context_used, context_peak, started_at, created_at)"
                 " VALUES ('p', 'A-1.1', 'ur', 'A-1', 'build', 0.5, 0.7, 't', 't')")
    for column in ("context_tokens", "context_peak_tokens", "context_window"):  # the v19 table had none of them
        conn.execute(f"ALTER TABLE run DROP COLUMN {column}")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (19)")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    row = c.execute("SELECT * FROM run").fetchone()
    assert (row["context_used"], row["context_peak"]) == (0.5, 0.7)  # the old fractions stay
    assert (row["context_tokens"], row["context_peak_tokens"], row["context_window"]) == (None, None, None)
    c.execute("UPDATE run SET context_tokens = 200000, context_peak_tokens = 280000, context_window = 400000")
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION == 20


def test_run_list_and_detail_return_tokens_window_and_fraction(api):  # noqa: F811
    add_run(api, "A-05.1", 0.82, 0.9, 328000, 360000, 400000)
    item = api.get("/v1/projects/demo/runs").json()["items"][0]
    assert (item["context_used"], item["context_tokens"], item["context_window"]) == (0.82, 328000, 400000)
    assert item["context_label"] == "82% (328k of 400k)"
    run = api.get("/v1/projects/demo/runs/A-05.1").json()
    assert (run["context_peak"], run["context_peak_tokens"], run["context_window"]) == (0.9, 360000, 400000)
    assert run["context_label"] == "82% (328k of 400k)"
    assert run["context_peak_label"] == "90% (360k of 400k)"


def test_old_row_shows_the_fraction_with_window_unknown(api):  # noqa: F811
    add_run(api, "A-05.1", 0.5, 0.7, "NULL", "NULL", "NULL")
    item = api.get("/v1/projects/demo/runs").json()["items"][0]
    assert item["context_tokens"] is None and item["context_window"] is None
    assert item["context_label"] == "50% (window unknown)"
    run = api.get("/v1/projects/demo/runs/A-05.1").json()
    assert run["context_peak_label"] == "70% (window unknown)"


def test_run_without_a_reading_has_no_label(api):  # noqa: F811
    add_run(api, "A-05.1", "NULL", "NULL", "NULL", "NULL", "NULL")
    assert api.get("/v1/projects/demo/runs").json()["items"][0]["context_label"] is None


def test_report_prints_tokens_and_window_and_marks_old_rows(tmp_path):
    from tools.context_report import report
    path = tmp_path / "r.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    for rid, tokens, peak_tokens, window in (("A-1.1", 100000, 120000, 400000), ("A-2.1", None, None, None)):
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, context_used, context_peak, context_tokens,"
                  " context_peak_tokens, context_window, started_at, created_at)"
                  " VALUES ('p', ?, ?, 'A', 'build', 0.25, 0.3, ?, ?, ?, 't', 't')",
                  (rid, "u" + rid, tokens, peak_tokens, window))
    c.commit()
    c.close()
    text = report(str(path), "p", [])
    new, old = (next(line for line in text.splitlines() if line.startswith(f"| {r} ")) for r in ("A-1.1", "A-2.1"))
    assert "| 120,000 | 400,000 | 30% |" in new
    assert "| 0 | window unknown | 30% |" in old

