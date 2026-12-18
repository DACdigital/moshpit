import json

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app

P = "/v1/projects/demo"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "api.db")) as c:
        yield c


@pytest.fixture
def project(client, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 201, r.text
    return P


def make_task(client, **body):
    return client.post(f"{P}/tasks", json={"title": "t", **body})


def test_task_is_stored_with_role_and_owns(client, project):
    r = make_task(client, role="backend-dev", owns=["src/api", "README.md"])
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["role_id"] == "backend-dev" and json.loads(t["owns"]) == ["src/api", "README.md"]
    got = client.get(f"{P}/tasks").json()["items"][0]
    assert got["role_id"] == "backend-dev" and json.loads(got["owns"]) == ["src/api", "README.md"]


def test_task_without_role_and_owns_still_works(client, project):
    t = make_task(client).json()
    assert t["role_id"] is None and t["owns"] is None


def test_unknown_role_is_refused(client, project):
    r = make_task(client, role="ghost")
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_ROLE"
    assert "ghost" in r.json()["error"]["message"]


def test_bad_owns_is_refused(client, project):
    for bad in ("src/api", [""], [3]):
        r = make_task(client, owns=bad)
        assert r.status_code == 422, bad


def test_overlapping_owns_is_refused_with_ids_and_paths(client, project):
    assert make_task(client, owns=["src/api"]).status_code == 201
    assert make_task(client, owns=["docs"]).status_code == 201
    r = make_task(client, owns=["src/api/routes.py", "tests"])
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "TASK_OWNS_OVERLAP"
    assert "T-1" in err["message"] and "src/api" in err["message"] and "T-2" not in err["message"]
    assert err["details"] == ["T-1: src/api"]
    assert len(client.get(f"{P}/tasks").json()["items"]) == 2  # nothing was stored


def test_finished_tasks_do_not_block_owns(client, project):
    t = make_task(client, owns=["src/api"]).json()
    conn = db.connect(client.app.state.db_path)
    conn.execute("UPDATE task SET status = 'cancelled' WHERE id = ?", (t["id"],))
    conn.commit()
    assert make_task(client, owns=["src/api"]).status_code == 201


def gate(client, **kw):
    return client.post(f"{P}/approvals", json={"gate": "spec", "title": "t", **kw})


def test_post_approval_returns_the_same_body_as_get(client, project):
    r = gate(client, payload={"a": 1})
    assert r.status_code == 201, r.text
    body = r.json()
    assert "approval" not in body and body["status"] == "open" and body["gate"] == "spec"
    assert client.get(f"{P}/approvals/{body['id']}").json() == body


def test_duplicate_open_gate_for_a_task_is_refused_with_the_existing_id(client, project):
    tid = make_task(client).json()["id"]
    first = gate(client, task_id=tid).json()
    r = gate(client, task_id=tid)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "DUPLICATE_GATE" and first["id"] in err["message"] and tid in err["message"]
    assert len(client.get(f"{P}/approvals").json()["items"]) == 1


def test_other_task_or_kind_is_not_a_duplicate(client, project):
    a, b = make_task(client).json()["id"], make_task(client).json()["id"]
    assert gate(client, task_id=a).status_code == 201
    assert gate(client, task_id=b).status_code == 201
    assert client.post(f"{P}/approvals", json={"gate": "risky", "title": "t", "task_id": a,
                                                "action": "Bash(ls)"}).status_code == 201


def test_decided_gate_does_not_block_a_new_one(client, project):
    tid = make_task(client).json()["id"]
    first = gate(client, task_id=tid).json()
    assert client.post(f"{P}/approvals/{first['id']}/decide", json={"outcome": "reject"}).status_code == 200
    assert gate(client, task_id=tid).status_code == 201


def test_denied_gate_is_a_403_with_the_reason(client, project):
    r = client.post(f"{P}/approvals", json={"gate": "risky", "title": "t", "agent_id": "A-05",
                                             "action": "Bash(rm -rf /tmp/x)"})
    assert r.status_code == 403
    err = r.json()["error"]
    assert err["code"] == "GATE_DENIED" and err["message"]
