"""moshpit's own pictures on disk (flow/picture_store.py) and the two routes that serve them."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.flow import picture_store
from moshpit.flow.pictures import Shot, Taken

URL = "/v1/projects/demo/tasks/T-1/pictures"
PNG = b"\x89PNG-phone"
NOW = "2026-01-02T03:04:05+00:00"


@pytest.fixture
def client(tmp_path, repo, monkeypatch):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the data folder is made in it
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        r = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
        assert r.status_code == 201, r.text
        with c.app.state.flow.conn() as db:
            db.execute("INSERT INTO task (project_id, id, uid, title, role_id, status, phase_id, branch, created_by,"
                       " created_at) VALUES ('demo', 'T-1', 'u1', 't', 'backend-dev', 'ready', 'build', 'task/t-1',"
                       " 'test', '2026-01-01')")
            db.commit()
        yield c


@pytest.fixture
def data(client):
    return Path(client.app.state.runs.data_dir)


def taken(*shots, **kw):
    return Taken("a" * 40, list(shots), **kw)


def save(data, result):
    picture_store.save(data, "demo", "T-1", result, NOW)


def test_the_record_names_each_picture_and_the_route_serves_it(client, data):
    save(data, taken(Shot("/", "/login", "phone", PNG), Shot("/", "/login", "desktop", PNG + b"2"),
                     old_packages=True))
    got = client.get(URL).json()
    files = [s.pop("file") for s in got["shots"]]
    assert got == {"kind": "moshpit", "commit": "a" * 40, "at": NOW, "reason": None, "old_packages": True, "inputs": None,
                   "shots": [{"page": "/", "reached": "/login", "size": "phone"},
                             {"page": "/", "reached": "/login", "size": "desktop"}]}
    r = client.get(f"{URL}/{files[1]}")
    assert r.content == PNG + b"2" and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_a_result_without_a_picture_keeps_its_reason(client, data):
    save(data, taken(reason="the setup command failed"))
    got = client.get(URL).json()
    assert got["shots"] == [] and got["reason"] == "the setup command failed"


def test_a_task_without_a_result_has_none(client):
    r = client.get(URL)
    assert r.status_code == 200 and r.json() is None
    assert client.get(f"{URL}/x.png").status_code == 404


def test_a_new_result_replaces_the_old_one(client, data):
    save(data, taken(Shot("/", "/", "phone", PNG)))
    old = client.get(URL).json()["shots"][0]["file"]
    save(data, taken(reason="no page was named"))
    assert client.get(f"{URL}/{old}").status_code == 404
    assert [p.name for p in (data / "pictures" / "demo" / "T-1").iterdir()] == ["record.json"]


@pytest.mark.parametrize("name", ["record.json", "stray.png", "..%2Frecord.json"])
def test_only_a_picture_of_the_record_is_served(client, data, name):
    save(data, taken(Shot("/", "/", "phone", PNG)))
    (data / "pictures" / "demo" / "T-1" / "stray.png").write_bytes(PNG)
    assert client.get(f"{URL}/{name}").status_code == 404


def test_a_link_in_place_of_a_picture_is_not_followed(client, data, tmp_path):
    save(data, taken(Shot("/", "/", "phone", PNG)))
    name = client.get(URL).json()["shots"][0]["file"]
    (tmp_path / "other").write_bytes(b"SECRET")
    at = data / "pictures" / "demo" / "T-1" / name
    at.unlink()
    at.symlink_to(tmp_path / "other")
    r = client.get(f"{URL}/{name}")
    assert r.status_code == 404 and b"SECRET" not in r.content


@pytest.mark.parametrize("text", ["not json", "[]", "\udcff", json.dumps({"kind": "moshpit"})])
def test_a_record_that_cannot_be_read_is_no_record(client, data, text):
    save(data, taken(Shot("/", "/", "phone", PNG)))
    (data / "pictures" / "demo" / "T-1" / "record.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    assert client.get(URL).json() is None
    assert client.get(f"{URL}/x.png").status_code == 404


@pytest.mark.parametrize("path", ["/v1/projects/demo/tasks/T-9/pictures", "/v1/projects/nope/tasks/T-1/pictures"])
def test_an_unknown_task_or_project_is_refused(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("entry", ["text", None, {}, {"file": None}, {"page": "/"}], ids=str)
def test_a_damaged_entry_of_the_record_is_no_such_picture(client, data, entry):
    save(data, taken(Shot("/", "/", "phone", PNG)))
    at = data / "pictures" / "demo" / "T-1" / "record.json"
    at.write_text(json.dumps({"shots": [entry]}))
    r = client.get(f"{URL}/x.png")
    assert r.status_code == 404 and r.json()["error"]["code"] == "PICTURE_NOT_FOUND"
