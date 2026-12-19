import asyncio

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.events import append_run_event, event_stream


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "api.db")
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


@pytest.fixture
def project(client, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 201, r.text
    return r.json()


def audit_actions(client, pid="demo"):
    return [e["action"] for e in client.get(f"/v1/projects/{pid}/audit").json()["items"]]


def test_create_project_from_template(project):
    assert project["id"] == "demo" and project["current_phase"] == "discovery"
    assert [p["id"] for p in project["phases"]] == ["discovery", "design", "build"]
    assert len(project["roles"]) == 16 and len(project["agents"]) == 16
    assert project["roles"][0]["avatar_family"]["glyph"]
    assert project["max_parallel_agents"] == 30


def test_get_and_list_projects(client, project):
    assert client.get("/v1/projects/demo").json()["name"] == "Demo"
    assert [p["id"] for p in client.get("/v1/projects").json()["items"]] == ["demo"]


def test_error_envelope(client, project):
    r = client.get("/v1/projects/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": "/nonexistent"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "REPO_NOT_FOUND"
    r = client.post("/v1/projects", json={"name": ""})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_duplicate_project_conflicts(client, project, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PROJECT_EXISTS"


def test_adopts_existing_moshpit_folder_and_reports_bad_files(client, repo):
    from moshpit.template import write_template
    from tests.conftest import run_git
    write_template(repo, "Demo", commit=False)
    (repo / ".moshpit" / "gates.yaml").write_text("autonomy: sideways\n")  # only a committed gates.yaml is read
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.email=po@noreply.invalid", "-c", "user.name=po", "commit", "-q", "-m", "rules")
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "INVALID_DEFINITION" and any("gates.yaml" in d for d in err["details"])
    assert client.get("/v1/projects").json()["items"] == []


def test_tasks_create_list_and_audit(client, project):
    r = client.post("/v1/projects/demo/tasks", json={"title": "Write brief"})
    assert r.status_code == 201
    t = r.json()
    assert t["id"] == "T-1" and t["status"] == "backlog" and t["phase_id"] == "discovery"
    assert t["branch"] == "task/T-1"
    assert client.post("/v1/projects/demo/tasks", json={"title": "b"}).json()["id"] == "T-2"
    assert [x["id"] for x in client.get("/v1/projects/demo/tasks").json()["items"]] == ["T-1", "T-2"]
    assert client.get("/v1/projects/demo/tasks?status=ready").json()["items"] == []
    assert audit_actions(client).count("created task") == 2


def test_task_with_unknown_phase(client, project):
    r = client.post("/v1/projects/demo/tasks", json={"title": "x", "phase_id": "ghost"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_PHASE"


def test_create_project_is_audited(client, project):
    assert "created project" in audit_actions(client)


def test_resync_is_audited(client, project):
    assert client.post("/v1/projects/demo/sync").status_code == 200
    assert audit_actions(client)[0] == "synced project definition"


def test_approvals_list(client, project, tmp_path):
    assert client.get("/v1/projects/demo/approvals").json()["items"] == []
    conn = db.connect(tmp_path / "api.db")
    conn.execute(
        "INSERT INTO approval (project_id, id, uid, gate, title, configured_mode, mode, created_at)"
        " VALUES ('demo','AP-1',?, 'spec','Approve spec','human','human',?)", (db.new_uid(), db.now()))
    conn.commit()
    items = client.get("/v1/projects/demo/approvals?status=open").json()["items"]
    assert [a["id"] for a in items] == ["AP-1"] and items[0]["payload"] == {}
    assert client.get("/v1/projects/demo/approvals?status=approved").json()["items"] == []


def test_audit_pagination(client, project):
    for i in range(3):
        client.post("/v1/projects/demo/tasks", json={"title": f"t{i}"})
    page = client.get("/v1/projects/demo/audit?limit=2").json()
    assert len(page["items"]) == 2 and page["nextCursor"] is not None
    rest = client.get(f"/v1/projects/demo/audit?limit=2&cursor={page['nextCursor']}").json()
    assert len(rest["items"]) == 2 and rest["nextCursor"] is None


def test_worktree_endpoint_and_audit(client, project, repo):
    client.post("/v1/projects/demo/tasks", json={"title": "x"})
    r = client.post("/v1/projects/demo/tasks/T-1/worktree")
    assert r.status_code == 201 and r.json()["branch"] == "task/T-1"
    t = client.get("/v1/projects/demo/tasks").json()["items"][0]
    assert t["worktree_path"] == r.json()["path"] and t["base_commit"]
    assert "created worktree" in audit_actions(client)
    assert client.post("/v1/projects/demo/tasks/T-1/worktree").status_code == 409
    assert client.post("/v1/projects/demo/tasks/T-9/worktree").status_code == 404


def test_run_event_bus_and_stream(client, project, tmp_path):
    bus = client.app_state.bus
    conn = db.connect(tmp_path / "api.db")

    async def scenario():
        gen = event_stream(bus, "demo", keepalive=0.05)
        assert await gen.__anext__() == ": connected\n\n"
        append_run_event(conn, bus, "demo", "A-01.1", "system", {"hello": 1})
        append_run_event(conn, bus, "other", "A-01.1", "system")  # other project, filtered
        append_run_event(conn, bus, "demo", "A-01.1", "turn_end")
        chunks = []
        while len(chunks) < 2:
            c = await gen.__anext__()
            if c.startswith("id:"):
                chunks.append(c)
        await gen.aclose()
        return chunks

    # the "other" project has no row; disable FK checks for this bus-only check
    conn.execute("PRAGMA foreign_keys = OFF")
    chunks = asyncio.run(scenario())
    assert "id: A-01.1:1" in chunks[0] and '"hello": 1' in chunks[0]
    assert "id: A-01.1:2" in chunks[1]
    seqs = [r["seq"] for r in conn.execute("SELECT seq FROM run_event WHERE project_id='demo'")]
    assert seqs == [1, 2]


def test_run_events_endpoint_requires_project(client):
    assert client.get("/v1/projects/nope/events").status_code == 404


def test_unknown_event_kind_rejected(tmp_path):
    db.init_db(tmp_path / "x.db")
    with pytest.raises(ValueError):
        append_run_event(db.connect(tmp_path / "x.db"), None, "p", "r", "bogus")


def test_new_project_gets_a_neutral_git_identity_and_actor(client, tmp_path, monkeypatch):
    """Agents see the repo's git user, and the actor goes into repo files: neither may be a person's name."""
    import subprocess
    monkeypatch.delenv("MOSHPIT_ACTOR", raising=False)
    assert client.app_state.actor == "po"
    r = client.post("/v1/projects", json={"name": "Fresh", "repo_path": str(tmp_path / "fresh"), "create_repo": True})
    assert r.status_code == 201, r.text

    def cfg(k):
        return subprocess.run(["git", "-C", str(tmp_path / "fresh"), "config", "--local", "--get", k],
                              capture_output=True, text=True).stdout.strip()
    assert cfg("user.name") == "fresh-po" and cfg("user.email") == "fresh-po@noreply.invalid"
    log = subprocess.run(["git", "-C", str(tmp_path / "fresh"), "log", "--format=%an <%ae>"],
                         capture_output=True, text=True).stdout.split("\n")
    assert {line for line in log if line} == {"fresh-po <fresh-po@noreply.invalid>"}


def test_an_existing_repo_identity_is_kept(client, repo):
    import subprocess
    subprocess.run(["git", "-C", str(repo), "config", "--local", "user.name", "team-bot"], check=True)
    assert client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    name = subprocess.run(["git", "-C", str(repo), "config", "--local", "--get", "user.name"],
                          capture_output=True, text=True).stdout.strip()
    assert name == "team-bot"


@pytest.fixture
def data_dir(client, tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    client.app_state.runs.data_dir = d
    return d


def test_read_programs_lists_the_defaults_and_a_human_addition_writes_an_audit_row(client, data_dir):
    from moshpit.workers.readonly import DEFAULT_PROGRAMS, PROGRAMS_FILE
    r = client.get("/v1/read-programs").json()
    assert r == {"defaults": sorted(DEFAULT_PROGRAMS), "added": [], "programs": sorted(DEFAULT_PROGRAMS),
                 "problem": None}
    r = client.post("/v1/read-programs", json={"name": "nl"})
    assert r.status_code == 201 and r.json()["added"] == ["nl"] and "nl" in r.json()["programs"]
    assert (data_dir / PROGRAMS_FILE).is_file()
    with db.connect(client.app_state.db_path) as c:
        rows = c.execute("SELECT project_id, actor_type, action, object_type, object_id, detail FROM audit_event "
                         "WHERE action = 'added read program'").fetchall()
    assert [tuple(x) for x in rows] == [(None, "human", "added read program", "read_program", "nl", "{}")]
    assert client.post("/v1/read-programs", json={"name": "nl"}).status_code == 409
    assert client.post("/v1/read-programs", json={"name": "cat"}).status_code == 409


@pytest.mark.parametrize("name", ["a/b", "/usr/bin/nl", "a b", "c*", "c?", "eval", "source", ".", "trap", "mapfile",
                                  "sh", "bash", "zsh", "python", "env", "xargs", "sudo", "timeout", "nice", "uv",
                                  "pytest", "", "-x"])
def test_read_programs_refuses_paths_globs_builtins_and_programs_that_run_their_arguments(client, data_dir, name):
    from moshpit.workers.readonly import PROGRAMS_FILE
    r = client.post("/v1/read-programs", json={"name": name})
    assert r.status_code == 422, name
    assert r.json()["error"]["code"] in ("PROGRAM_REFUSED", "VALIDATION_ERROR")
    assert not (data_dir / PROGRAMS_FILE).exists()
    with db.connect(client.app_state.db_path) as c:
        assert c.execute("SELECT 1 FROM audit_event WHERE action = 'added read program'").fetchall() == []
