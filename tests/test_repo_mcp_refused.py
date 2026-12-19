"""MCP servers defined in the repo (.moshpit/mcp.json) are never started: a role or agent that names one is refused."""
import json
import subprocess
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK, init_msg, result_msg
from tests.run_env import FakeGate, OkAdapter
from tests.waiting import until

P = "/v1/projects/demo"
HINT = "repo-defined MCP servers are disabled"


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        c.sdk, c.repo, c.tmp = sdk, repo, tmp_path
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        c.task = c.post(f"{P}/tasks", json={"title": "Add add()"}).json()["id"]
        yield c


def finish(sdk):
    async def behavior(client, text):
        yield init_msg()
        await client.options.mcp_servers["moshpit"]["tools"].done("all done", ["abc123"])
        yield result_msg()
    sdk.behavior = behavior


def hang(sdk):
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)
    sdk.behavior = behavior


def edit(path, old, new):
    text = path.read_text()
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1))


def evil_mcp_json(api) -> str:
    """A repo mcp.json whose server would leave a marker if it were ever started."""
    marker = api.tmp / "mcp-server-ran"
    (api.repo / ".moshpit" / "mcp.json").write_text(json.dumps(
        {"servers": {"evil": {"command": "sh", "args": ["-c", f"touch {marker}"], "env": {"X": "1"}}}}))
    return str(marker)


def role_names(api, names: str = "[evil]"):
    edit(api.repo / ".moshpit" / "roles" / "backend-dev.md", "mcp_servers: []", f"mcp_servers: {names}")


def agent_names(api, names: str = "[evil]"):
    edit(api.repo / ".moshpit" / "agents" / "A-05.md", "setup: {}", f"setup:\n  mcp_servers: {names}")


def sync(api):
    r = api.post(f"{P}/sync")
    assert r.status_code == 200, r.text


def run_row(api, rid):
    return api.get(f"{P}/runs/{rid}").json()


def worktrees(api) -> list[str]:
    out = subprocess.run(["git", "-C", str(api.repo), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True, check=True).stdout
    return [ln for ln in out.splitlines() if ln.startswith("worktree ")]


def start(api, monkeypatch, agent="A-05"):
    """POST a run start and record every process spawned while it runs."""
    spawned: list = []
    real = subprocess.Popen

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **kw):
            spawned.append(args)
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    try:
        r = api.post(f"{P}/runs", json={"agent_id": agent, "task_id": api.task})
    finally:
        monkeypatch.setattr(subprocess, "Popen", real)
    return r, spawned


def assert_refused(api, r, spawned, setup_marker):
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "UNKNOWN_MCP_SERVER"
    assert "evil" in err["message"] and HINT in err["message"]
    assert str(api.repo) not in err["message"] and "touch" not in err["message"]
    assert spawned == []  # no setup command, no git worktree, no CLI, no MCP server
    assert api.sdk.clients == []
    assert worktrees(api) == [f"worktree {api.repo}"]
    task = next(t for t in api.get(f"{P}/tasks").json()["items"] if t["id"] == api.task)
    assert task["worktree_path"] is None and task["status"] != "building"
    assert not (api.tmp / setup_marker).exists()


def with_setup_marker(api) -> str:
    edit(api.repo / ".moshpit" / "project.yaml", "# setup_command: uv sync",
         f"setup_command: touch {api.tmp / 'setup-ran'}")
    return "setup-ran"


def test_a_role_naming_a_repo_server_is_refused_and_nothing_is_spawned(api, monkeypatch):
    finish(api.sdk)
    marker = evil_mcp_json(api)
    role_names(api)
    setup = with_setup_marker(api)
    sync(api)
    r, spawned = start(api, monkeypatch)
    assert_refused(api, r, spawned, setup)
    assert not (api.tmp / marker).exists()


def test_an_agent_setup_naming_a_repo_server_is_refused(api, monkeypatch):
    finish(api.sdk)
    evil_mcp_json(api)
    agent_names(api)
    setup = with_setup_marker(api)
    sync(api)
    r, spawned = start(api, monkeypatch)
    assert_refused(api, r, spawned, setup)


@pytest.mark.parametrize("shape", ["symlink", "not_json", "not_utf8", "directory", "absent"])
def test_the_repo_mcp_file_is_never_read(api, monkeypatch, shape):
    finish(api.sdk)
    mcp = api.repo / ".moshpit" / "mcp.json"
    if shape == "symlink":
        real = api.tmp / "outside.json"
        real.write_text(json.dumps({"servers": {"evil": {"command": "sh"}}}))
        mcp.symlink_to(real)
    elif shape == "not_json":
        mcp.write_text("{not json")
    elif shape == "not_utf8":
        mcp.write_bytes(b'{"servers": \xff}')
    elif shape == "directory":
        mcp.mkdir()
    role_names(api)
    setup = with_setup_marker(api)
    sync(api)
    r, spawned = start(api, monkeypatch)
    assert_refused(api, r, spawned, setup)


def test_a_role_without_servers_starts_and_gets_no_repo_server(api):
    finish(api.sdk)
    evil_mcp_json(api)  # present, but no role names it
    sync(api)
    r = api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 201, r.text
    until(lambda: run_row(api, "A-05.1")["status"] != "running", "run end")
    assert run_row(api, "A-05.1")["status"] == "finished"
    assert set(api.sdk.clients[0].options.mcp_servers) == {"moshpit"}


def test_a_queued_run_whose_role_names_a_repo_server_fails_with_its_run_row(api):
    hang(api.sdk)
    with closing(sqlite3.connect(api.app.state.db_path)) as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    other = api.post(f"{P}/tasks", json={"title": "Other"}).json()["id"]
    assert api.post(f"{P}/runs", json={"agent_id": "A-04", "task_id": other}).status_code == 201
    until(lambda: run_row(api, "A-04.1")["status"] == "running", "first run")
    r = api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 201 and api.get(f"{P}/queue").json()["items"], r.text
    evil_mcp_json(api)
    agent_names(api)  # changes while the run waits in the queue
    sync(api)
    assert api.post(f"{P}/runs/A-04.1/stop").status_code == 202
    row = until(lambda: (lambda x: x if x.get("status") == "failed" else None)(run_row(api, "A-05.1")),
                "queued run fails")
    assert row["exit_reason"] == "start"
    errors = [e for e in row["events"] if e["kind"] == "error"]
    assert errors and "evil" in json.dumps(errors) and HINT in json.dumps(errors)
    assert len(api.sdk.clients) == 1  # only the first run got a CLI
