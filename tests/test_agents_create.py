import sqlite3
import subprocess
import sys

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


def commit_hook(repo, script):
    """Plant a pre-commit hook: every commit of the repo runs `script` and then fails for real."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{script}\nexit 1\n")
    hook.chmod(0o755)
    return hook


def names(client):
    return [a["stage_name"] for a in client.get(url()).json()["items"]]


def status(repo):
    return subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "-uall", ".moshpit/agents"],
                          capture_output=True, text=True, check=True).stdout


def add(client, project, name="Night Owl"):
    return client.post(url(), json={"role": project["roles"][0]["id"], "stage_name": name})


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_commit_leaves_no_agent_and_the_same_name_works_again(client, project, repo):
    before, hook = names(client), commit_hook(repo, "")

    r = add(client, project)

    assert r.status_code == 409 and r.json()["error"]["code"] == "GIT_FAILED", r.text
    assert names(client) == before
    assert not (repo / ".moshpit" / "agents" / "A-17.md").exists() and status(repo) == ""

    hook.unlink()
    again = add(client, project)
    assert again.status_code == 201 and again.json()["id"] == "A-17", again.text


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_file_somebody_else_wrote_meanwhile_stays_and_so_does_its_agent(client, project, repo):
    commit_hook(repo, "sed -i 's/^stage_name: .*/stage_name: Somebody Else/' .moshpit/agents/A-17.md")

    r = add(client, project)

    assert r.status_code == 409 and r.json()["error"]["code"] == "GIT_FAILED", r.text
    assert "stage_name: Somebody Else" in (repo / ".moshpit" / "agents" / "A-17.md").read_text()
    assert "Somebody Else" in names(client) and "Night Owl" not in names(client)


@pytest.mark.usefixtures("repo_hooks_run")
def test_the_first_error_is_told_when_the_files_cannot_be_read_again(client, project, repo, caplog):
    commit_hook(repo, "echo 'not an agent' > .moshpit/agents/A-17.md")

    r = add(client, project)

    assert r.status_code == 409 and r.json()["error"]["code"] == "GIT_FAILED", r.text
    assert "agent A-17 was not committed and could not be taken back" in caplog.text


WORK = {
    "task": "INSERT INTO task (project_id, id, uid, phase_id, title, branch, agent_id, created_by, created_at)"
            " VALUES ('demo', 'T-9', 'u-9', 'build', 't', 'b', 'A-17', 'x', 'now')",
    "run": "INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
           " VALUES ('demo', 'R-9', 'u-9', 'A-17', 'plan', 'now', 'now')",
}


@pytest.mark.usefixtures("repo_hooks_run")
@pytest.mark.parametrize("kind", WORK)
def test_an_agent_that_already_has_work_is_kept(client, project, repo, tmp_path, caplog, kind):
    # a dispatch between the sync and the commit: the hook puts its row in
    script = tmp_path / "dispatch.py"
    script.write_text(f"import sqlite3\nc = sqlite3.connect({str(tmp_path / 'db' / 'api.db')!r})\n"
                      f"c.execute({WORK[kind]!r})\nc.commit()\n")
    commit_hook(repo, f"'{sys.executable}' '{script}'")

    r = add(client, project)

    assert r.status_code == 409 and r.json()["error"]["code"] == "GIT_FAILED", r.text
    assert "Night Owl" in names(client) and (repo / ".moshpit" / "agents" / "A-17.md").exists()
    assert "agent A-17 was not committed but already has work: it is kept" in caplog.text


def test_a_failed_first_sync_leaves_no_file(client, project, repo, tmp_path):
    database = sqlite3.connect(tmp_path / "db" / "api.db")
    database.execute("CREATE TRIGGER no_new BEFORE INSERT ON agent WHEN NEW.id = 'A-17' "
                     "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END")
    database.commit()

    with pytest.raises(sqlite3.IntegrityError, match="refused by the test"):
        add(client, project)
    assert not (repo / ".moshpit" / "agents" / "A-17.md").exists()

    database.execute("DROP TRIGGER no_new")
    database.commit()
    database.close()
    assert add(client, project).status_code == 201
