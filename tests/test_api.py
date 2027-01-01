import re

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.events import append_run_event, event_stream


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "db" / "api.db")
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
    assert project["max_parallel_agents"] == 6


def test_get_and_list_projects(client, project):
    assert client.get("/v1/projects/demo").json()["name"] == "Demo"
    assert [p["id"] for p in client.get("/v1/projects").json()["items"]] == ["demo"]


def test_the_project_route_cleans_every_agent_step(client, project):
    """The crew card reads its step from this route: whatever an agent's status is, the step leaves cleaned, so the
    token never reaches a card. FAKE secret only."""
    conn = db.connect(client.app_state.db_path)
    try:
        for aid, status in (("A-04", "starting"), ("A-05", "running"), ("A-08", "paused")):
            conn.execute("UPDATE agent SET status = ?, step = ? WHERE project_id = 'demo' AND id = ?",
                         (status, "API_TOKEN=fakevalue\nwhile the shelf count runs", aid))
        conn.commit()
    finally:
        conn.close()
    agents = {a["id"]: a["step"] for a in client.get("/v1/projects/demo").json()["agents"]}
    for aid in ("A-04", "A-05", "A-08"):
        assert agents[aid] == "API_TOKEN=<secret>\nwhile the shelf count runs"
    assert "fakevalue" not in client.get("/v1/projects/demo").text


def test_error_envelope(client, project, tmp_path):
    r = client.get("/v1/projects/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(tmp_path / "nonexistent")})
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


FORGE_FIELDS = ("pr_number", "pr_url", "forge_state", "forge_error", "forge_claimed_at")


def test_task_replies_always_carry_the_forge_fields_as_null(client, project):
    created = client.post("/v1/projects/demo/tasks", json={"title": "Write brief"}).json()
    listed = client.get("/v1/projects/demo/tasks").json()["items"][0]
    for t in (created, listed):
        assert all(k in t and t[k] is None for k in FORGE_FIELDS)


def test_task_with_unknown_phase(client, project):
    r = client.post("/v1/projects/demo/tasks", json={"title": "x", "phase_id": "ghost"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_PHASE"


def test_create_project_is_audited(client, project):
    assert "created project" in audit_actions(client)


def test_resync_is_audited(client, project):
    assert client.post("/v1/projects/demo/sync").status_code == 200
    assert audit_actions(client)[0] == "synced project definition"


def _set_worktree_dir(repo, value: str) -> None:
    f = repo / ".moshpit" / "project.yaml"
    f.write_text(re.sub(r"^worktree_dir: .*$", lambda _: f"worktree_dir: {value}", f.read_text(), flags=re.M))


def _stored_worktree_dir(tmp_path) -> str:
    conn = db.connect(tmp_path / "db" / "api.db")
    try:
        return conn.execute("SELECT worktree_dir FROM project WHERE id = 'demo'").fetchone()["worktree_dir"]
    finally:
        conn.close()


@pytest.mark.parametrize("value", [
    "/etc/wts", "'..'", "../out", "a/../..", "''", "'.'", "./wts", "wts/", "a//b", "~/../x",
])
def test_resync_refuses_a_worktree_dir_that_is_not_a_plain_relative_path(client, project, repo, tmp_path, value):
    """A refused value is a 422 INVALID_DEFINITION that names the field; nothing is synced and the stored value
    stays the default."""
    _set_worktree_dir(repo, value)
    r = client.post("/v1/projects/demo/sync")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "INVALID_DEFINITION"
    assert any(d.startswith("project.yaml: worktree_dir: ") for d in err["details"]), err["details"]
    assert str(tmp_path) not in " ".join(err["details"])
    assert _stored_worktree_dir(tmp_path) == ".worktrees"


def test_resync_refuses_a_worktree_dir_in_the_data_folder(client, project, repo, tmp_path):
    data = tmp_path / "db"  # the folder that holds the database and the notes the server writes
    for value in (str(data / "wt"), "../" + repo.name + "-x/wt"):
        _set_worktree_dir(repo, value)
        r = client.post("/v1/projects/demo/sync")
        assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DEFINITION"
    assert _stored_worktree_dir(tmp_path) == ".worktrees"


def test_resync_refuses_a_link_in_the_worktree_dir(client, project, repo, tmp_path):
    out = tmp_path / "outside"
    out.mkdir()
    (repo / "wt").symlink_to(out)
    for value in ("wt", "wt/sub"):
        _set_worktree_dir(repo, value)
        r = client.post("/v1/projects/demo/sync")
        assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DEFINITION"
        assert any("worktree_dir has a link or a file in its path" in d for d in r.json()["error"]["details"])
    assert _stored_worktree_dir(tmp_path) == ".worktrees" and list(out.iterdir()) == []


@pytest.mark.parametrize("value", [".worktrees", "wts", ".wt/sub"])
def test_resync_takes_the_default_and_a_plain_relative_worktree_dir(client, project, repo, tmp_path, value):
    _set_worktree_dir(repo, value)
    assert client.post("/v1/projects/demo/sync").status_code == 200
    assert _stored_worktree_dir(tmp_path) == value


def test_a_new_project_with_a_bad_worktree_dir_is_not_created(client, repo):
    from moshpit.template import write_template

    write_template(repo, "Demo")
    _set_worktree_dir(repo, "/etc/wts")
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DEFINITION"
    assert client.get("/v1/projects").json()["items"] == []


def test_approvals_list(client, project, tmp_path):
    assert client.get("/v1/projects/demo/approvals").json()["items"] == []
    conn = db.connect(tmp_path / "db" / "api.db")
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


@pytest.mark.parametrize("cursor", ["99999999999999999999", "-1"])
def test_audit_cursor_out_of_range_is_refused_with_a_422(client, project, cursor):
    """The cursor goes into sqlite as an int64: one past that edge raises OverflowError and the route answers 500, a
    negative one is taken and matches nothing. Both are bad requests: a 422 that names the field."""
    r = client.get(f"/v1/projects/demo/audit?cursor={cursor}")
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert any(d.startswith("query.cursor: ") for d in err["details"]), err["details"]


def test_audit_cursor_at_the_int64_edge_is_still_a_valid_request(client, project):
    """The control for the bound above: the largest cursor sqlite can hold is still a good request, and newest first
    it gives the same page as no cursor at all."""
    plain = client.get("/v1/projects/demo/audit").json()
    edge = client.get(f"/v1/projects/demo/audit?cursor={2 ** 63 - 1}").json()
    assert edge == plain and edge["items"]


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
    conn = db.connect(tmp_path / "db" / "api.db")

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
    chunks = client.portal.call(scenario)
    assert "id: A-01.1:1" in chunks[0] and '"hello": 1' in chunks[0]
    assert "id: A-01.1:2" in chunks[1]
    seqs = [r["seq"] for r in conn.execute("SELECT seq FROM run_event WHERE project_id='demo'")]
    assert seqs == [1, 2]


def test_run_events_endpoint_requires_project(client):
    assert client.get("/v1/projects/nope/events").status_code == 404


def test_unknown_event_kind_rejected(tmp_path):
    db.init_db(tmp_path / "db" / "x.db")
    with pytest.raises(ValueError):
        append_run_event(db.connect(tmp_path / "db" / "x.db"), None, "p", "r", "bogus")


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


def test_read_programs_lists_the_defaults_and_an_addition_needs_a_human_session(client, data_dir):
    from moshpit.workers.readonly import DEFAULT_PROGRAMS, PROGRAMS_FILE
    r = client.get("/v1/read-programs").json()
    assert r == {"defaults": sorted(DEFAULT_PROGRAMS), "added": [], "programs": sorted(DEFAULT_PROGRAMS),
                 "problem": None}
    # an addition needs a human session: no route writes the file for a caller that is not one
    r = client.post("/v1/read-programs", json={"name": "nl"})
    assert r.status_code == 403 and "needs a human session" in r.json()["error"]["message"]
    assert not (data_dir / PROGRAMS_FILE).exists()
    assert client.get("/v1/read-programs").json()["added"] == []
    with db.connect(client.app_state.db_path) as c:
        assert c.execute("SELECT 1 FROM audit_event WHERE action = 'added read program'").fetchall() == []


@pytest.mark.parametrize("body", [{"name": "nl"}, {"name": "cat"}, {"name": "eval"}, {"name": "a/b"}, {"name": ""},
                                  {"name": "python3.12"}, {}, {"x": 1}])
def test_posting_a_read_program_is_refused_with_403_whatever_the_body(client, data_dir, body):
    from moshpit.workers.readonly import PROGRAMS_FILE
    r = client.post("/v1/read-programs", json=body)
    assert r.status_code == 403, body
    assert not (data_dir / PROGRAMS_FILE).exists()
