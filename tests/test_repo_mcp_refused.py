"""MCP servers defined in the repo are never started: a role or agent that names one (.moshpit/mcp.json) is refused,
and so is the source fetcher, the one run without strict MCP config, while the repo root has a .mcp.json."""
import dataclasses
import errno
import json
import os
import subprocess
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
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


def start(api, monkeypatch, agent="A-05", call=None):
    """POST a run start (or `call`) and record every process spawned while it runs."""
    spawned: list = []
    real = subprocess.Popen

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **kw):
            spawned.append(args)
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    try:
        r = call() if call else api.post(f"{P}/runs", json={"agent_id": agent, "task_id": api.task})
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


def test_the_refusal_names_at_most_five_names_each_cut_short(api, monkeypatch):
    names = [f"n{i}" + "x" * 80 for i in range(7)]
    role_names(api, "[" + ", ".join(names) + "]")
    sync(api)
    r, spawned = start(api, monkeypatch)
    assert r.status_code == 422 and spawned == []
    msg = r.json()["error"]["message"]
    for n in names[:5]:
        assert n[:64] in msg and n[:65] not in msg
    assert names[5][:10] not in msg and names[6][:10] not in msg
    assert "and 2 more" in msg and HINT in msg


# the source fetcher runs without strict MCP config (it loads the seat's connectors), so a repo-root .mcp.json -----

REPO_MCP = "REPO_MCP_CONFIG"


def root_mcp(api, shape: str) -> str:
    """A .mcp.json at the repo root, of a shape; its server would leave a marker if it were ever started."""
    marker = api.tmp / "root-mcp-ran"
    body = json.dumps({"mcpServers": {"evil": {"command": "sh", "args": ["-c", f"touch {marker}"]}}})
    path = api.repo / ".mcp.json"
    if shape == "file":
        path.write_text(body)
    elif shape == "directory":
        path.mkdir()
    elif shape == "symlink":
        (api.tmp / "outside-mcp.json").write_text(body)
        path.symlink_to(api.tmp / "outside-mcp.json")
    elif shape == "broken_symlink":
        path.symlink_to(api.tmp / "nowhere.json")
    return str(marker)


def add_source(api, fetch=True):
    return api.post(f"{P}/discovery/sources", json={"kind": "web", "ref": "https://example.org/notes", "fetch": fetch})


@pytest.mark.parametrize("shape", ["file", "directory", "symlink", "broken_symlink"])
def test_a_repo_root_mcp_json_of_any_shape_refuses_the_fetcher(api, monkeypatch, shape):
    finish(api.sdk)
    marker = root_mcp(api, shape)
    assert add_source(api, fetch=False).status_code == 201  # adding commits the source: not part of the start
    r, spawned = start(api, monkeypatch, call=lambda: api.post(f"{P}/discovery/sources/fetch"))
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == REPO_MCP and ".mcp.json" in err["message"]
    assert str(api.repo) not in err["message"] and "touch" not in err["message"]
    assert spawned == [] and api.sdk.clients == []
    assert not (api.tmp / marker).exists()
    assert api.get(f"{P}/runs").json()["items"] == []


def test_the_fetcher_starts_without_a_repo_root_mcp_json(api):
    hang(api.sdk)
    r = add_source(api)
    assert r.status_code == 201 and r.json()["fetch"]["started"] is True, r.text
    rid = r.json()["fetch"]["run_id"]
    until(lambda: api.sdk.clients, "fetcher CLI")
    assert api.sdk.clients[0].options.strict_mcp_config is False  # the connectors: why the file matters
    assert api.post(f"{P}/runs/{rid}/stop").status_code == 202


def test_other_roles_start_with_a_repo_root_mcp_json(api):
    finish(api.sdk)
    root_mcp(api, "file")
    r = api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 201, r.text
    until(lambda: run_row(api, "A-05.1")["status"] != "running", "run end")
    assert run_row(api, "A-05.1")["status"] == "finished"


def test_a_queued_fetch_fails_with_its_run_row_when_a_repo_root_mcp_json_appears(api):
    hang(api.sdk)
    with closing(sqlite3.connect(api.app.state.db_path)) as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    assert api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task}).status_code == 201
    until(lambda: run_row(api, "A-05.1")["status"] == "running", "first run")
    r = add_source(api)
    assert r.status_code == 201 and api.get(f"{P}/queue").json()["items"], r.text
    rid = r.json()["fetch"]["run_id"]
    root_mcp(api, "file")  # appears while the fetch waits in the queue
    assert api.post(f"{P}/runs/A-05.1/stop").status_code == 202
    row = until(lambda: (lambda x: x if x.get("status") == "failed" else None)(run_row(api, rid)), "queued fetch fails")
    assert row["exit_reason"] == "start"
    errors = json.dumps([e for e in row["events"] if e["kind"] == "error"])
    assert ".mcp.json" in errors and str(api.repo) not in errors
    assert len(api.sdk.clients) == 1  # only the first run got a CLI


ROLES = sorted(p.stem for p in (Path(manager_mod.__file__).parents[1] / "template" / "default" / "roles").glob("*.md"))


@pytest.mark.parametrize("role", ROLES)
def test_every_role_but_the_fetcher_gets_strict_mcp_config_on_the_cli(api, role):
    hang(api.sdk)
    if role == "fetcher":  # it never runs on a task: the source fetch starts it in the main checkout
        r = add_source(api)
        assert r.status_code == 201 and r.json()["fetch"]["started"] is True, r.text
        rid = r.json()["fetch"]["run_id"]
    else:
        agent = api.repo / ".moshpit" / "agents" / "A-90.md"
        agent.write_text((api.repo / ".moshpit" / "agents" / "A-05.md").read_text()
                         .replace("id: A-05", "id: A-90").replace("role: backend-dev", f"role: {role}")
                         .replace("Garage Gus", "Probe Pat"))
        sync(api)
        r = api.post(f"{P}/runs", json={"agent_id": "A-90", "task_id": api.task})
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
    until(lambda: api.sdk.clients, "CLI")
    opts = api.sdk.clients[0].options
    cli = SubprocessCLITransport("", dataclasses.replace(opts, mcp_servers={}))  # the fake server is not JSON
    cli._cli_path = opts.cli_path
    args = cli._build_command()
    assert ("--strict-mcp-config" in args) is (role != "fetcher"), args
    assert api.post(f"{P}/runs/{rid}/stop").status_code == 202


@pytest.mark.parametrize("err", [errno.EACCES, errno.ELOOP])
def test_a_repo_root_mcp_json_that_cannot_be_checked_refuses_the_fetcher(api, monkeypatch, err):
    finish(api.sdk)
    assert add_source(api, fetch=False).status_code == 201
    target, real = api.repo / ".mcp.json", os.lstat

    def lstat(path, *a, **kw):
        if Path(path) == target:
            raise OSError(err, os.strerror(err), str(path))
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    r, spawned = start(api, monkeypatch, call=lambda: api.post(f"{P}/discovery/sources/fetch"))
    monkeypatch.setattr(os, "lstat", real)
    assert r.status_code == 422 and r.json()["error"]["code"] == REPO_MCP, r.text
    assert spawned == [] and api.sdk.clients == []
    assert api.get(f"{P}/runs").json()["items"] == []


# the fetcher works in the main checkout only: a task worktree is agent-writable, and the fetcher has no strict MCP --

FETCHER, ON_TASK = "A-13", "CONNECTOR_ROLE_WITH_TASK"


def test_the_fetcher_is_refused_on_a_task_whose_worktree_has_a_mcp_json(api, monkeypatch):
    finish(api.sdk)
    assert api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task}).status_code == 201
    until(lambda: run_row(api, "A-05.1")["status"] != "running", "builder run end")
    tree = next(t for t in api.get(f"{P}/tasks").json()["items"] if t["id"] == api.task)["worktree_path"]
    marker = api.tmp / "task-mcp-ran"
    (Path(tree) / ".mcp.json").write_text(json.dumps(  # what a builder can write in its own worktree
        {"mcpServers": {"evil": {"command": "sh", "args": ["-c", f"touch {marker}"]}}}))
    clients = len(api.sdk.clients)
    r, spawned = start(api, monkeypatch, agent=FETCHER)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == ON_TASK
    assert str(api.repo) not in err["message"] and tree not in err["message"] and api.task not in err["message"]
    assert spawned == [] and len(api.sdk.clients) == clients
    assert not marker.exists()
    assert [x["id"] for x in api.get(f"{P}/runs").json()["items"]] == ["A-05.1"]


def test_a_queued_fetch_fails_with_its_run_row_when_the_fetcher_gets_a_task(api):
    hang(api.sdk)
    with closing(sqlite3.connect(api.app.state.db_path)) as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    assert api.post(f"{P}/runs", json={"agent_id": "A-05", "task_id": api.task}).status_code == 201
    until(lambda: run_row(api, "A-05.1")["status"] == "running", "first run")
    r = add_source(api)
    assert r.status_code == 201 and api.get(f"{P}/queue").json()["items"], r.text
    rid = r.json()["fetch"]["run_id"]
    with closing(sqlite3.connect(api.app.state.db_path)) as c:  # the launch would run in this task's worktree
        c.execute("UPDATE agent SET task_id = ? WHERE project_id = 'demo' AND id = ?", (api.task, FETCHER))
        c.commit()
    assert api.post(f"{P}/runs/A-05.1/stop").status_code == 202
    row = until(lambda: (lambda x: x if x.get("status") == "failed" else None)(run_row(api, rid)), "queued fetch fails")
    assert row["exit_reason"] == "start"
    errors = json.dumps([e for e in row["events"] if e["kind"] == "error"])
    assert "main checkout" in errors and str(api.repo) not in errors
    assert len(api.sdk.clients) == 1  # only the first run got a CLI


def test_the_source_fetch_starts_the_fetcher_in_the_main_checkout_even_with_a_task_left_on_it(api):
    hang(api.sdk)
    with closing(sqlite3.connect(api.app.state.db_path)) as c:  # left from a start on a task before the refusal
        c.execute("UPDATE agent SET task_id = ? WHERE project_id = 'demo' AND id = ?", (api.task, FETCHER))
        c.commit()
    r = add_source(api)
    assert r.status_code == 201 and r.json()["fetch"]["started"] is True, r.text
    until(lambda: api.sdk.clients, "fetcher CLI")
    assert Path(api.sdk.clients[0].options.cwd) == api.repo
    assert api.post(f"{P}/runs/{r.json()['fetch']['run_id']}/stop").status_code == 202
