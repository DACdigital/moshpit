"""One project, one owner's seat: the owner is shown, and an agent on another person's seat is refused."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK
from tests.run_env import FakeGate, OkAdapter


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(FakeSDK()), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        c.task = c.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
        c.db = tmp_path / "db" / "api.db"
        c.repo = repo
        yield c


def add_user(api, uid, name):
    conn = sqlite3.connect(api.db)
    conn.execute("INSERT INTO user (id, uid, name, created_at) VALUES (?, ?, ?, 'now')", (uid, "uid-" + uid, name))
    conn.commit()
    conn.close()


def set_agent_seat(api, agent, uid):
    conn = sqlite3.connect(api.db)
    conn.execute("UPDATE agent SET seat_user_id = ? WHERE id = ?", (uid, agent))
    conn.commit()
    conn.close()


def set_owner(api, uid):
    path = api.repo / ".moshpit" / "project.yaml"
    path.write_text(path.read_text() + f"seat_owner: {uid}\n")
    assert api.post("/v1/projects/demo/sync").status_code == 200


def test_header_data_names_the_seat_owner(api):
    add_user(api, "ada", "Ada Owner")
    set_owner(api, "ada")
    assert api.get("/v1/projects/demo").json()["seat_owner"] == {"id": "ada", "name": "Ada Owner"}


def test_unset_owner_falls_back_to_the_first_user(api):
    add_user(api, "first", "First User")
    add_user(api, "second", "Second User")
    assert api.get("/v1/projects/demo").json()["seat_owner"] == {"id": "first", "name": "First User"}


def test_no_users_means_the_default_seat(api):
    assert api.get("/v1/projects/demo").json()["seat_owner"] == {"id": "default", "name": "default"}


def test_agent_on_another_persons_seat_is_refused_with_both_names(api):
    add_user(api, "ada", "Ada Owner")
    add_user(api, "bob", "Bob Other")
    set_owner(api, "ada")
    set_agent_seat(api, "A-05", "bob")
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "SEAT_OWNER_MISMATCH"
    assert "Ada Owner" in err["message"] and "Bob Other" in err["message"] and "demo" in err["message"]
    assert str(api.repo) not in err["message"]


def test_agent_on_the_owners_seat_starts(api):
    add_user(api, "ada", "Ada Owner")
    set_owner(api, "ada")
    set_agent_seat(api, "A-05", "ada")
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 201


def test_dispatcher_waits_with_the_same_reason(api):
    from moshpit.flow.dispatcher import Dispatcher
    add_user(api, "ada", "Ada Owner")
    add_user(api, "bob", "Bob Other")
    set_owner(api, "ada")
    set_agent_seat(api, "A-05", "bob")
    conn = sqlite3.connect(api.db)
    conn.row_factory = sqlite3.Row
    reason = Dispatcher._seat_block(conn, api.app.state.runs, "demo", "A-05")
    conn.close()
    assert reason and "Ada Owner" in reason and "Bob Other" in reason
