import json

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app

P = "/v1/projects/demo"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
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
    assert "T-1" in err["message"] and "src/api/routes.py" in err["message"] and "T-2" not in err["message"]
    assert err["details"] == ["T-1: src/api/routes.py"]  # the caller's own entry, not the other task's path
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


def _burst(n, call):
    """Run n calls at the same moment behind a barrier; return their responses."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(n)

    def run(_):
        barrier.wait()
        return call()

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


def test_concurrent_duplicate_gates_give_one_201_and_five_409(client, project):
    tid = make_task(client).json()["id"]
    rs = _burst(6, lambda: gate(client, task_id=tid))
    assert sorted(r.status_code for r in rs) == [201, 409, 409, 409, 409, 409]
    winner = next(r for r in rs if r.status_code == 201).json()["id"]
    assert all(r.json()["error"]["code"] == "DUPLICATE_GATE" and winner in r.json()["error"]["message"]
               for r in rs if r.status_code == 409)
    assert len(client.get(f"{P}/approvals").json()["items"]) == 1


def test_concurrent_tasks_with_the_same_owns_give_one_201_and_five_409(client, project):
    rs = _burst(6, lambda: make_task(client, owns=["src/a"]))
    assert sorted(r.status_code for r in rs) == [201, 409, 409, 409, 409, 409]
    assert all(r.json()["error"]["code"] == "TASK_OWNS_OVERLAP" for r in rs if r.status_code == 409)
    assert len(client.get(f"{P}/tasks").json()["items"]) == 1


@pytest.mark.parametrize("bad", [["src/../../etc"], ["."], ["/"], ["/abs/src"], ["./"], ["  "], ["a", ".."],
                                 ["C:\\x"], ["../x"]])
def test_unsafe_owns_is_refused_naming_the_entry(client, project, bad):
    r = make_task(client, owns=bad)
    assert r.status_code == 422, bad
    err = r.json()["error"]
    assert err["code"] == "INVALID_OWNS"
    named = [e.strip() for e in bad if e.strip()]
    assert not named or any(e in err["message"] for e in named)


def test_owns_is_stored_and_compared_normalised(client, project):
    t = make_task(client, owns=["./src//api/", "src\\lib", "src/x/../y"]).json()
    assert json.loads(t["owns"]) == ["src/api", "src/lib", "src/y"]
    for clash in (["src/api/routes.py"], ["src/../src/lib"], ["./src/y/"]):
        r = make_task(client, owns=clash)
        assert r.status_code == 409 and r.json()["error"]["code"] == "TASK_OWNS_OVERLAP", clash


def test_overlap_reply_names_only_the_other_task_id_and_the_callers_paths(client, project):
    conn = db.connect(client.app.state.db_path)
    first = make_task(client, owns=["src/api"]).json()["id"]
    conn.execute("UPDATE task SET owns = ? WHERE id = ?", (json.dumps(["/home/secret/src/api", "src"]), first))
    conn.commit()
    r = make_task(client, owns=["src/api/x.py"])
    err = r.json()["error"]
    assert r.status_code == 409 and first in err["message"]
    assert "secret" not in r.text and err["details"] == [f"{first}: src/api/x.py"]


@pytest.mark.parametrize("status,code", [("retired", "ROLE_NOT_USABLE"), ("proposed", "ROLE_NOT_USABLE")])
def test_inactive_role_is_refused(client, project, status, code):
    conn = db.connect(client.app.state.db_path)
    conn.execute("UPDATE role SET status = ? WHERE id = 'backend-dev'", (status,))
    conn.commit()
    r = make_task(client, role="backend-dev")
    assert r.status_code == 422 and r.json()["error"]["code"] == code
    assert "backend-dev" in r.json()["error"]["message"] and status in r.json()["error"]["message"]


def test_non_builder_role_is_refused(client, project):
    r = make_task(client, role="reviewer")
    assert r.status_code == 422 and r.json()["error"]["code"] == "ROLE_NOT_USABLE"
    assert "reviewer" in r.json()["error"]["message"]


@pytest.mark.parametrize("stored", [["./src//api/"], ["src\\api"], ["/src/api/"], ["src/x/../api"], ["../outside", "src/api/"]])
def test_stored_legacy_shaped_owns_still_clash(client, project, stored):
    first = make_task(client, owns=["docs"]).json()["id"]
    conn = db.connect(client.app.state.db_path)
    conn.execute("UPDATE task SET owns = ? WHERE id = ?", (json.dumps(stored), first))
    conn.commit()
    r = make_task(client, owns=["src/api/x.py"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "TASK_OWNS_OVERLAP", stored


def test_stored_owns_that_cannot_be_normalised_never_raise(client, project):
    first = make_task(client, owns=["docs"]).json()["id"]
    conn = db.connect(client.app.state.db_path)
    conn.execute("UPDATE task SET owns = ? WHERE id = ?", (json.dumps(["", ".", "\x00"]), first))
    conn.commit()
    assert make_task(client, owns=["src/api/x.py"]).status_code == 201


def test_huge_owns_list_is_refused_by_count_before_the_lock(client, project, monkeypatch):
    def no_lock(conn):
        raise AssertionError("write lock taken")
    monkeypatch.setattr(db, "begin_write", no_lock)
    body = {"title": "t", "owns": [f"src/d{i}/f.py" for i in range(100_000)]}
    r = client.post(f"{P}/tasks", json=body)
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_OWNS"
    assert "100000 entries" in r.json()["error"]["message"]  # refused by the count, no entry was looked at
    assert "200" in r.json()["error"]["message"]


def test_overlong_owns_entry_is_refused_naming_the_limit(client, project):
    r = make_task(client, owns=["a/" + "b" * 600])
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_OWNS"
    assert "500" in r.json()["error"]["message"]
    assert make_task(client, owns=[f"d{i}/f" for i in range(200)]).status_code == 201


@pytest.mark.parametrize("bad", ["src/a\x00b", "src/a\nb", "src/a\tb", "src/\x7fx"])
def test_control_characters_in_owns_are_refused(client, project, bad):
    r = make_task(client, owns=[bad])
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_OWNS", repr(bad)


@pytest.mark.parametrize("bad", ["src/a\u2028b", "src/a\u2029b", "src/a\x85b", "src/a\x9fb"])
def test_unicode_line_separators_and_c1_controls_in_owns_are_refused(client, project, bad):
    r = make_task(client, owns=[bad])
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_OWNS", repr(bad)
