import subprocess

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "db" / "api.db")
    with TestClient(app) as c:
        yield c


@pytest.fixture
def project(client, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 201, r.text
    return r.json()


def url(pid="demo"):
    return f"/v1/projects/{pid}/agents"


def test_create_agent(client, project, repo):
    role = project["roles"][0]["id"]
    r = client.post(url(), json={"role": role, "stage_name": "Night Owl", "seed": 42,
                                 "prompt_additions": "Be brief."})
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["id"] == "A-17" and a["stage_name"] == "Night Owl" and a["role_id"] == role
    assert a["created_by"] == "human" and a["def_status"] == "active"
    assert a["avatar"] == {"seed": 42} and a["setup"] == {} and a["prompt_additions"] == "Be brief."
    text = (repo / ".moshpit" / "agents" / "A-17.md").read_text()
    assert "stage_name: Night Owl" in text and text.rstrip().endswith("Be brief.")
    log = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%s"], capture_output=True,
                         text=True, check=True).stdout.strip()
    assert log == "Add agent A-17 (Night Owl)"
    detail = client.get("/v1/projects/demo").json()
    assert "A-17" in [x["id"] for x in detail["agents"]]
    assert "A-17" in [x["id"] for x in client.get(url()).json()["items"]]
    events = client.get("/v1/projects/demo/audit").json()["items"]
    assert "created agent" in [e["action"] for e in events]


def test_random_seed_when_missing(client, project):
    a = client.post(url(), json={"role": project["roles"][0]["id"], "stage_name": "Echo"}).json()
    assert isinstance(a["avatar"]["seed"], int)


def test_stage_name_taken(client, project):
    taken = project["agents"][0]["stage_name"]
    r = client.post(url(), json={"role": project["roles"][0]["id"], "stage_name": taken})
    assert r.status_code == 409 and r.json()["error"]["code"] == "STAGE_NAME_TAKEN"


def test_unknown_role(client, project):
    r = client.post(url(), json={"role": "nope", "stage_name": "Echo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_ROLE"


def test_retired_role(client, project, repo):
    role = project["roles"][0]["id"]
    f = repo / ".moshpit" / "roles" / f"{role}.md"
    f.write_text(f.read_text().replace("status: active", "status: retired", 1))
    assert client.post("/v1/projects/demo/sync").status_code == 200
    r = client.post(url(), json={"role": role, "stage_name": "Echo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_ROLE"


def test_model_override(client, project, repo):
    r = client.post(url(), json={"role": project["roles"][0]["id"], "stage_name": "Echo", "model": "haiku"})
    assert r.status_code == 201
    assert r.json()["setup"] == {"model": "haiku"}
    assert "model: haiku" in (repo / ".moshpit" / "agents" / "A-17.md").read_text()
    bad = client.post(url(), json={"role": project["roles"][0]["id"], "stage_name": "Foxtrot", "model": "gpt"})
    assert bad.status_code == 422


def test_validation_limits(client, project):
    role = project["roles"][0]["id"]
    r = client.post(url(), json={"role": role, "stage_name": "Echo", "prompt_additions": "x" * 4001})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    r = client.post(url(), json={"role": role, "stage_name": "x" * 41})
    assert r.status_code == 422
    r = client.post(url(), json={"role": role, "stage_name": "   "})
    assert r.status_code == 422
