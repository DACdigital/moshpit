"""One integrations.yaml: the run manager's data dir. The REST project, the MCP get_project and every start path read
that file, never the folder of the database. A guard makes any read through the database folder fail the test."""

import asyncio

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.integrations import config
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunError, RunManager
from tests.fakes import FakeSDK
from tests.flow_env import make_api
from tests.run_env import Env, FakeGate, OkAdapter
from tests.test_control_mcp import Mcp
from tests.test_local_model import BOX, set_model
from tests.test_runs import run

GOOD = {"label": {"kind": "external", "name": "FAKE Acme GmbH"}}
BAD = {"po": {"kind": "agent", "role": "lead"}}


def put(folder, seats_doc, **more):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"seats": seats_doc, **more}}))


@pytest.fixture(autouse=True)
def no_db_folder(monkeypatch):
    """Nothing in these tests may find the data dir through the database."""
    def boom(conn):
        raise AssertionError("integrations.yaml was looked up through the database folder")
    monkeypatch.setattr(config, "data_dir_of", boom)


# REST and MCP -----------------------------------------------------------------------------------------------

@pytest.fixture
def nested(tmp_path, repo, monkeypatch):
    """The database sits in a sub folder; the run manager's data dir is another folder."""
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(db_path=tmp_path / "sub" / "x.db")
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(FakeSDK()), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        yield c


def test_rest_seats_come_from_the_managers_file_not_the_db_folder(nested, tmp_path):
    put(tmp_path / "data", GOOD)
    p = nested.get("/v1/projects/demo").json()
    assert p["seats"]["label"]["source"] == "configured" and p["seats"]["label"]["name"] == "FAKE Acme GmbH"
    assert p["config_error"] is None


def test_rest_ignores_a_broken_file_in_the_db_folder(nested, tmp_path):
    put(tmp_path / "data", GOOD)
    put(tmp_path / "sub", BAD)
    p = nested.get("/v1/projects/demo").json()
    assert p["config_error"] is None and p["seats"]["label"]["source"] == "configured"


def test_rest_and_config_error_name_the_same_file(nested, tmp_path):
    put(tmp_path / "data", BAD)
    put(tmp_path / "sub", GOOD)
    p = nested.get("/v1/projects/demo").json()
    assert p["config_error"] and "demo.seats.po" in p["config_error"]
    assert p["seats"]["label"]["source"] == "default"


def test_mcp_get_project_reads_the_managers_file(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.delenv("MOSHPIT_MCP_TOKEN", raising=False)
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        put(client.app.state.runs.data_dir, GOOD)
        label = Mcp(f).ok("get_project", project_id="demo")["seats"]["label"]
        assert label["source"] == "configured" and label["name"] == "FAKE Acme GmbH"


def test_serve_with_another_db_folder_uses_one_file_for_the_detail_and_a_start(tmp_path, repo, monkeypatch):
    """The app as `moshpit serve --db <folder>/x.db` builds it: the manager keeps its default data dir under home."""
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    app = create_app(db_path=tmp_path / "elsewhere" / "x.db")
    assert app.state.runs.data_dir == tmp_path / "home" / ".moshpit"
    put(app.state.runs.data_dir, BAD)
    put(tmp_path / "elsewhere", GOOD)  # the database folder holds a good file: it must not matter
    with TestClient(app) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        p = c.get("/v1/projects/demo").json()
        assert p["config_error"] and "demo.seats.po" in p["config_error"]
        with pytest.raises(RunError) as e:
            asyncio.run(app.state.runs.start_phase_run("demo", "A-02", "analyse"))
        assert e.value.code == "AUTH_CONFIG" and "demo.seats.po" in e.value.message
        put(app.state.runs.data_dir, GOOD)
        p = c.get("/v1/projects/demo").json()
        assert p["config_error"] is None and p["seats"]["label"]["source"] == "configured"


# every start path -------------------------------------------------------------------------------------------

@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    e = Env(tmp_path, repo, monkeypatch)
    e.data = tmp_path / "data"
    yield e
    e.close()


def starts(env):
    """The start paths, each as a callable that tries once."""
    return {
        "start_run": lambda: env.mgr.start_run("demo", "A-05", env.task()),
        "start_lead": lambda: env.mgr.start_lead("demo"),
        "start_phase_run": lambda: env.mgr.start_phase_run("demo", "A-02", "analyse"),
    }


@pytest.mark.parametrize("path", ["start_run", "start_lead", "start_phase_run"])
def test_a_start_is_refused_by_a_bad_section_in_the_managers_file(env, tmp_path, path):
    put(env.data, BAD)
    put(tmp_path, GOOD)  # the database folder holds a good file: it must not matter
    with pytest.raises(RunError) as e:
        asyncio.run(starts(env)[path]())
    assert e.value.code == "AUTH_CONFIG"
    assert env.q("SELECT id FROM run") == []


@pytest.mark.parametrize("path", ["start_run", "start_lead", "start_phase_run"])
def test_a_start_ignores_a_bad_section_in_the_db_folder(env, tmp_path, path):
    put(env.data, GOOD)
    put(tmp_path, BAD)

    async def go():
        await starts(env)[path]()
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.q("SELECT id FROM run")


def test_resume_is_refused_by_a_bad_section_in_the_managers_file(env, tmp_path):
    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    rid = env.q("SELECT id FROM run")[0]["id"]
    put(env.data, BAD)
    put(tmp_path, GOOD)
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.resume_run("demo", rid))
    assert e.value.code == "AUTH_CONFIG"


def test_the_dispatcher_launch_follows_the_managers_file(env, tmp_path, monkeypatch):
    """A run waiting in the queue is checked again at launch, against the manager's file."""
    put(env.data, GOOD)
    tid = env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)

    async def go():
        assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        put(env.data, BAD)
        put(tmp_path, GOOD)
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()

    asyncio.run(go())
    assert env.agent("A-05")["status"] == "failed" and "integrations.yaml" in env.agent("A-05")["step"]


# local and API key runs (seats_only branch) -----------------------------------------------------------------

def endpoints_and(seats_doc, **more):
    return {"models": {"endpoints": {"box": BOX}}, "seats": seats_doc, **more}


def put_all(folder, doc):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "integrations.yaml").write_text(yaml.safe_dump({"demo": doc}))


def test_a_local_run_with_a_bad_seats_section_is_refused_and_leaves_no_run(env):
    put_all(env.data, endpoints_and(BAD))
    set_model(env.conn, "A-05", "local:box/qwen")
    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", env.task()))
    assert e.value.status == 422 and e.value.code == "AUTH_CONFIG" and "demo.seats.po" in e.value.message
    assert env.q("SELECT id FROM run") == []


def test_the_same_local_run_starts_with_a_valid_seats_section(env):
    put_all(env.data, endpoints_and(GOOD))
    set_model(env.conn, "A-05", "local:box/qwen")

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.settle()
        await env.mgr.stop_all()

    run(go())
    assert env.q("SELECT id FROM run")


def test_an_api_key_run_with_a_bad_seats_section_is_refused(env, monkeypatch):
    monkeypatch.setenv("FAKE_KEY_ENV", "FAKE-key-value")
    put_all(env.data, {"auth": {"mode": "api_key", "key_env": "FAKE_KEY_ENV"}, "seats": BAD})
    with pytest.raises(RunError) as e:
        run(env.mgr.start_run("demo", "A-05", env.task()))
    assert e.value.status == 422 and e.value.code == "AUTH_CONFIG"
    assert env.q("SELECT id FROM run") == []


def test_a_queued_local_run_is_checked_for_seats_again_at_launch(env, monkeypatch):
    put_all(env.data, endpoints_and(GOOD))
    set_model(env.conn, "A-05", "local:box/qwen")
    tid = env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda e: False)

    async def go():
        assert (await env.mgr.start_run("demo", "A-05", tid))["state"] == "queued"
        put_all(env.data, endpoints_and(BAD))  # breaks after the first check
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()

    run(go())
    assert env.agent("A-05")["status"] == "failed" and "demo.seats.po" in env.agent("A-05")["step"]
    assert env.q("SELECT status FROM run WHERE status = 'running'") == []
