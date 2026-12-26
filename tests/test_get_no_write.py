"""A page that is only read writes nothing. Every GET route is asked, on projects that lack the rows a later step
makes (an old database): no request may change the database or leave a write transaction open. A write holds the
database's one write lock, and a page asks for its data over and over. The route table is walked, so a route added
later is covered or fails here."""

import re

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount

from moshpit import api, db
from tests.test_host_guard import _walk
from tests.ui_demo import DEMO_ID, seed_demo

OLD = "old-shop"  # a project row and nothing else
UI = {"sec-fetch-site": "same-origin"}  # the routes meant for the operator's own page answer only to it
PARAMS = {"tid": "T-1", "rid": "R-90", "version": "1", "name": "index.html", "item_id": "I-1", "item": "I-1",
          "sid": "1", "run": "1", "scenario": "S1", "kind": "role", "oid": "architect"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    (tmp_path / "old").mkdir()
    conn = db.connect(tmp_path / "m.db")
    try:
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, current_phase)"
                     " VALUES (?,?,?,?,?, 'discovery')", (OLD, db.new_uid(), "Old shop", str(tmp_path / "old"), db.now()))
        conn.execute("DELETE FROM discovery")
        # An ended run whose time split nobody stored yet, as one from before the statistics.
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, exit_reason, started_at, ended_at,"
                     " created_at) VALUES (?, 'R-unstored', ?, 'A-05', 'build', 'finished', 'completed', ?, ?, ?)",
                     (DEMO_ID, db.new_uid(), "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00",
                      "2026-01-01T00:00:00+00:00"))
        conn.commit()
    finally:
        conn.close()

    async def one_event(*_args):  # the real stream never ends
        yield ": ping\n\n"

    monkeypatch.setattr(api, "event_stream", one_event)
    return api.create_app(tmp_path / "m.db")


def _gets(app):
    for prefix, r in _walk(app.routes):
        if not isinstance(r, Mount) and "GET" in (r.methods or ("GET",)):
            yield prefix + r.path


def _urls(path, approval):
    ids = {**PARAMS, "aid": approval if "/approvals/" in path else "A-01"}
    for pid in (DEMO_ID, OLD) if "{pid}" in path else ("",):
        url = re.sub(r"\{(\w+)[^}]*\}", lambda m: pid if m[1] == "pid" else ids[m[1]], path)
        yield url


def test_no_get_route_writes(app, monkeypatch):
    wrote = []
    url = ""
    real_close = db.Connection.close

    def close(conn):
        try:
            if conn.total_changes or conn.in_transaction:
                wrote.append(url)
        finally:
            real_close(conn)

    with db.connect(app.state.db_path) as c:
        approval = c.execute("SELECT id FROM approval ORDER BY rowid").fetchone()["id"]
    monkeypatch.setattr(db.Connection, "close", close)
    client = TestClient(app, headers=UI)  # not entered: the app's startup work writes, and it is no page read
    status = {}
    for path in _gets(app):
        for url in _urls(path, approval):
            status[url] = client.get(url).status_code
            left = [c for c in list(db._live) if _open(c)]
            if left:
                wrote.append(url)
                for c in left:
                    c.rollback()
    assert status["/v1/overview"] == 200 and status[f"/v1/projects/{OLD}/next"] == 200
    assert not {u: s for u, s in status.items() if s >= 500}
    assert not sorted(set(wrote))


def _open(conn) -> bool:
    try:
        return conn.in_transaction
    except db.sqlite3.ProgrammingError:  # closed
        return False
