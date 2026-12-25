"""Each run knows its task: new runs at their start, older runs from the reviews and approvals that name both."""

import asyncio
import sqlite3

import pytest

from moshpit import db
from tests.run_env import Env
from tests.test_runs import finish_behavior


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def test_two_builder_runs_and_a_review_are_listed_under_the_task(env):
    env.sdk.behavior = finish_behavior()

    async def body():
        tid = env.task()
        first = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(first["id"])["status"] != "running")
        second = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(second["id"])["status"] != "running")
        env.conn.execute("UPDATE task SET status = 'review' WHERE project_id = 'demo' AND id = ?", (tid,))
        env.conn.commit()
        review = await env.mgr.start_run("demo", "A-07", tid)
        await env.until(lambda: env.run(review["id"])["status"] != "running")

        listed = env.q("SELECT id FROM run WHERE project_id = 'demo' AND task_id = ? ORDER BY created_at, rowid", tid)
        assert [r["id"] for r in listed] == [first["id"], second["id"], review["id"]]

    asyncio.run(body())


def _v35(tmp_path):
    """A database as schema 35 left it: no run.task_id."""
    path = tmp_path / "old" / "run.db"
    db.init_db(path)
    c = sqlite3.connect(path)
    c.execute("ALTER TABLE run DROP COLUMN task_id")
    c.execute("DELETE FROM schema_version")
    c.execute("INSERT INTO schema_version VALUES (35)")
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    for rid in ("reviewed", "asked", "unknown", "two"):
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                  " VALUES ('p', ?, ?, 'a', 'build', 't', 't')", (rid, rid))
    c.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, created_at)"
              " VALUES ('p', 'r1', 'T-1', 'reviewed', 'approve', 't')")
    for n, (rid, tid) in enumerate((("asked", "T-2"), ("two", "T-2"), ("two", "T-3"))):
        c.execute("INSERT INTO approval (project_id, id, uid, gate, title, task_id, run_id, configured_mode, mode,"
                  " created_at) VALUES ('p', ?, ?, 'risky', 'x', ?, ?, 'human', 'human', 't')",
                  (f"AP-{n}", f"ap{n}", tid, rid))
    c.execute("UPDATE project SET lead_role = 'lead' WHERE id = 'p'")
    c.execute("INSERT INTO agent (project_id, id, uid, role_id, stage_name, def_status, created_by, created_at)"
              " VALUES ('p', 'L', 'uL', 'lead', 'Lead', 'active', 't', 't')")
    c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
              " VALUES ('p', 'led', 'led', 'L', 'build', 't', 't')")
    c.execute("INSERT INTO approval (project_id, id, uid, gate, title, task_id, run_id, configured_mode, mode,"
              " created_at) VALUES ('p', 'AP-led', 'apled', 'risky', 'x', 'T-4', 'led', 'human', 'human', 't')")
    # run ids repeat between projects: another project's review of its own "unknown" run says nothing about p's
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('q', 'uq', 'Q', '/q', 't')")
    c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
              " VALUES ('q', 'unknown', 'q-unknown', 'a', 'build', 't', 't')")
    c.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, created_at)"
              " VALUES ('q', 'rq', 'T-9', 'unknown', 'approve', 't')")
    c.commit()
    c.close()
    return path


def test_older_runs_are_linked_only_where_the_records_name_one_task(tmp_path):
    path = _v35(tmp_path)
    db.init_db(path)
    c = db.connect(path)
    got = {(r["project_id"], r["id"]): r["task_id"] for r in c.execute("SELECT project_id, id, task_id FROM run")}
    c.close()
    assert got == {("p", "reviewed"): "T-1", ("p", "asked"): "T-2", ("p", "unknown"): None, ("p", "two"): None,
                   ("p", "led"): None, ("q", "unknown"): "T-9"}
