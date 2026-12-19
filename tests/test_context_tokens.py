"""Context use is stored and shown as absolute tokens with the window size, next to the fraction."""

import asyncio

import pytest

from moshpit import db
from moshpit.runs.routes import context_label
from tests.run_env import Env
from tests.test_run_api import api  # noqa: F401  (fixture)
from tests.test_runs import hang_behavior

RUN = ("INSERT INTO run (project_id, id, uid, agent_id, mode, status, context_used, context_peak, context_tokens,"
       " context_peak_tokens, context_window, context_peak_window, started_at, created_at)"
       " VALUES ('demo', '{id}', 'u-{id}', 'A-05', 'build', 'finished', {used}, {peak}, {tokens}, {peak_tokens},"
       " {window}, {peak_window}, 't', 't')")


def add_run(api, rid, used, peak, tokens, peak_tokens, window, peak_window=None):  # noqa: F811
    peak_window = window if peak_window is None else peak_window
    c = db.connect(api.app.state.db_path)
    c.execute(RUN.format(id=rid, used=used, peak=peak, tokens=tokens, peak_tokens=peak_tokens, window=window, peak_window=peak_window))
    c.commit()
    c.close()


def test_migration_from_v19_adds_the_columns_and_keeps_old_rows(tmp_path):
    path = tmp_path / "db" / "v19.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, context_used, context_peak, started_at, created_at)"
                 " VALUES ('p', 'A-1.1', 'ur', 'A-1', 'build', 0.5, 0.7, 't', 't')")
    for column in ("context_tokens", "context_peak_tokens", "context_window", "context_peak_window"):  # the v19 table had none of them
        conn.execute(f"ALTER TABLE run DROP COLUMN {column}")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (19)")
    conn.commit()
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    row = c.execute("SELECT * FROM run").fetchone()
    assert (row["context_used"], row["context_peak"]) == (0.5, 0.7)  # the old fractions stay
    assert (row["context_tokens"], row["context_peak_tokens"], row["context_window"], row["context_peak_window"]) == (None,) * 4
    c.execute("UPDATE run SET context_tokens = 200000, context_peak_tokens = 280000, context_window = 400000, context_peak_window = 400000")
    assert c.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_migrated_and_fresh_databases_have_the_same_run_columns(tmp_path):
    fresh = tmp_path / "db" / "fresh.db"
    db.init_db(fresh)
    old = tmp_path / "db" / "old.db"
    db.init_db(old)
    conn = db.connect(old)
    for column in ("context_tokens", "context_peak_tokens", "context_window", "context_peak_window"):
        conn.execute(f"ALTER TABLE run DROP COLUMN {column}")
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version VALUES (19)")
    conn.commit()
    conn.close()
    db.init_db(old)
    cols = lambda p: {r["name"]: r["type"] for r in db.connect(p).execute("PRAGMA table_info(run)")}  # noqa: E731
    assert cols(old) == cols(fresh)


@pytest.mark.parametrize("args,expected", [
    ((0.82, 328000, 400000), "82% (328k of 400k)"),
    ((0.5, 328000, 0), "50% (window unknown)"),  # a zero window is not a window
    ((0.5, None, 400000), "50% (window unknown)"),
    ((1.2, 480000, 400000), "120% (480k of 400k)"),  # tokens above the window are shown as stored
    ((None, 328000, 400000), None),
    ((0.5, 1_500, 1_000_000), "50% (2k of 1M)"),  # 1500 rounds half up
    ((0.5, 1_500_000, 2_500_000), "50% (1.5M of 2.5M)"),
    ((0.5, 500, 1_000_000), "50% (500 of 1M)"),
    ((0.5, 999_600, 1_000_000), "50% (1M of 1M)"),
])
def test_context_label_edges(args, expected):
    assert context_label(*args) == expected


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
    path = tmp_path / "db" / "r.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    for rid, tokens, peak_tokens, window in (("A-1.1", 100000, 120000, 400000), ("A-2.1", None, None, None)):
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, context_used, context_peak, context_tokens,"
                  " context_peak_tokens, context_window, context_peak_window, started_at, created_at)"
                  " VALUES ('p', ?, ?, 'A', 'build', 0.25, 0.3, ?, ?, ?, ?, 't', 't')",
                  (rid, "u" + rid, tokens, peak_tokens, window, window))
    c.commit()
    c.close()
    text = report(str(path), "p", [])
    new, old = (next(line for line in text.splitlines() if line.startswith(f"| {r} ")) for r in ("A-1.1", "A-2.1"))
    assert "| 120,000 | 400,000 | 30% |" in new
    assert "| 0 | window unknown | 30% |" in old



# the write path: a turn end stores tokens and window next to the fraction ---------------------

@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def turn_ends(env, *contexts):
    """Start a run, then deliver these turn_end context readings in order. The run is paused so a reading only stores."""
    env.sdk.behavior = hang_behavior()
    tid = env.task()
    seen = []

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: ("demo", "A-05.1") in env.mgr.live)
        live = env.mgr.live[("demo", "A-05.1")]
        live.paused = True
        for ctx in contexts:
            await env.mgr._on_turn_end(live, {"context": ctx})
            seen.append(env.run("A-05.1"))
        await env.mgr.stop_all()

    asyncio.run(go())
    return seen


def test_turn_end_stores_tokens_window_and_the_peak_that_goes_with_them(env):
    first, second = turn_ends(env, {"total_tokens": 328_000, "max_tokens": 400_000, "fraction": 0.82},
                              {"total_tokens": 100_000, "max_tokens": 400_000, "fraction": 0.25})
    assert (first["context_tokens"], first["context_window"]) == (328_000, 400_000)
    assert (second["context_tokens"], second["context_used"]) == (100_000, 0.25)
    assert (second["context_peak"], second["context_peak_tokens"], second["context_peak_window"]) == (0.82, 328_000, 400_000)


def test_reading_without_tokens_or_window_keeps_what_is_stored(env):
    _, bare = turn_ends(env, {"total_tokens": 328_000, "max_tokens": 400_000, "fraction": 0.82},
                        {"total_tokens": None, "max_tokens": None, "fraction": 0.9})
    assert bare["context_used"] == 0.9 and bare["context_peak"] == 0.9  # the fraction still counts
    assert (bare["context_tokens"], bare["context_window"]) == (328_000, 400_000)  # not wiped
    assert (bare["context_peak_tokens"], bare["context_peak_window"]) == (328_000, 400_000)


def test_reading_without_max_tokens_keeps_the_old_window(env):
    _, second = turn_ends(env, {"total_tokens": 100_000, "max_tokens": 400_000, "fraction": 0.25},
                          {"total_tokens": 120_000, "fraction": 0.3})
    assert (second["context_tokens"], second["context_window"]) == (120_000, 400_000)
    assert (second["context_peak_tokens"], second["context_peak_window"]) == (120_000, 400_000)


def test_window_change_mid_run_labels_the_peak_with_its_own_window(env):
    _, second = turn_ends(env, {"total_tokens": 360_000, "max_tokens": 400_000, "fraction": 0.9},
                          {"total_tokens": 50_000, "max_tokens": 200_000, "fraction": 0.25})
    assert (second["context_tokens"], second["context_window"]) == (50_000, 200_000)  # the live reading
    assert (second["context_peak_tokens"], second["context_peak_window"]) == (360_000, 400_000)  # the peak


def test_peak_label_uses_the_window_of_the_peak(api):  # noqa: F811
    add_run(api, "A-05.1", 0.25, 0.9, 50_000, 360_000, 200_000, peak_window=400_000)
    run = api.get("/v1/projects/demo/runs/A-05.1").json()
    assert run["context_label"] == "25% (50k of 200k)"
    assert run["context_peak_label"] == "90% (360k of 400k)"


def test_report_uses_the_window_of_the_peak(tmp_path):
    from tools.context_report import report
    path = tmp_path / "db" / "w.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, context_used, context_peak, context_tokens,"
              " context_peak_tokens, context_window, context_peak_window, started_at, created_at)"
              " VALUES ('p', 'A-1.1', 'u1', 'A', 'build', 0.25, 0.9, 50000, 360000, 200000, 400000, 't', 't')")
    c.commit()
    c.close()
    row = next(line for line in report(str(path), "p", []).splitlines() if line.startswith("| A-1.1 "))
    assert "| 360,000 | 400,000 | 90% |" in row
