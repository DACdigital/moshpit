import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK, init_msg, rate_limit_msg, result_msg, text_msg
from tests.run_env import FakeGate, OkAdapter
from tests.waiting import until


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        c.sdk = sdk
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        c.task = c.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
        yield c


def hang(sdk):
    async def behavior(client, text):
        yield init_msg()
        yield rate_limit_msg(five=0.4, seven=0.6)
        if text.startswith("Task"):
            await client._gate.wait()
            yield result_msg(subtype="error_during_execution", is_error=True)
        else:
            yield text_msg("fine")
            yield result_msg()
    sdk.behavior = behavior


def wait_for(api, rid, cond, wait_s=30.0):
    seen = {}

    def poll():
        seen["run"] = api.get(f"/v1/projects/demo/runs/{rid}").json()
        return seen["run"] if cond(seen["run"]) else None

    return until(poll, f"run {rid}", wait_s, observe=lambda: seen["run"])


def test_run_lifecycle_over_http(api):
    hang(api.sdk)
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task})
    assert r.status_code == 201 and r.json()["id"] == "A-05.1" and r.json()["state"] in ("running", "waiting")
    run = wait_for(api, "A-05.1", lambda r: any(e["kind"] == "rate_limit" for e in r["events"]))
    assert run["status"] == "running" and run["events"][0]["seq"] == 1
    later = api.get("/v1/projects/demo/runs/A-05.1", params={"after_seq": 1}).json()
    assert all(e["seq"] > 1 for e in later["events"])

    # a turn is running: the message is queued, and goes out at turn end
    q = api.post("/v1/projects/demo/runs/A-05.1/messages", json={"text": "queued hi"})
    assert q.status_code == 202 and q.json()["queued"] is True and q.json()["message_id"] == "m1"
    items = api.get("/v1/projects/demo/runs/A-05.1/messages").json()["items"]
    assert [m["text"] for m in items] == ["queued hi"]
    assert api.post("/v1/projects/demo/runs/A-05.1/interrupt").status_code == 202
    wait_for(api, "A-05.1", lambda r: any(e["kind"] == "turn_end" for e in r["events"]))
    wait_for(api, "A-05.1", lambda r: sum(e["kind"] == "turn_end" for e in r["events"]) == 2)
    assert api.get("/v1/projects/demo/runs/A-05.1/messages").json()["items"] == []
    r = api.post("/v1/projects/demo/runs/A-05.1/messages", json={"text": "hi"})
    assert r.status_code == 202 and r.json()["queued"] is False
    wait_for(api, "A-05.1", lambda r: sum(e["kind"] == "turn_end" for e in r["events"]) == 3)

    assert api.post("/v1/projects/demo/runs/A-05.1/stop").status_code == 202
    run = wait_for(api, "A-05.1", lambda r: r["status"] != "running")
    assert run["status"] == "interrupted" and run["exit_reason"] == "stopped"
    err = api.post("/v1/projects/demo/runs/A-05.1/stop")
    assert err.status_code == 409 and err.json()["error"]["code"] == "RUN_NOT_ACTIVE"

    r2 = api.post("/v1/projects/demo/runs/A-05.1/resume", json={"prompt": "go on"})
    assert r2.status_code == 201 and r2.json()["id"] == "A-05.2"
    run2 = wait_for(api, "A-05.2", lambda r: any(e["kind"] == "turn_end" for e in r["events"]))
    assert run2["resumed_from"] == "A-05.1"


def test_usage_meter_and_queue(api):
    hang(api.sdk)
    assert api.get("/v1/usage/meter").json() == {"seats": []}
    api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task})
    wait_for(api, "A-05.1", lambda r: any(e["kind"] == "rate_limit" for e in r["events"]))
    seat = api.get("/v1/usage/meter").json()["seats"][0]
    assert seat["seat"] == "default"
    assert seat["five_hour"]["utilization"] == 0.4 and seat["seven_day"]["utilization"] == 0.6
    assert api.get("/v1/projects/demo/queue").json() == {"items": []}
    api.post("/v1/projects/demo/runs/A-05.1/stop")


def test_errors(api):
    assert api.get("/v1/projects/demo/runs/A-05.7").json()["error"]["code"] == "RUN_NOT_FOUND"
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-99", "task_id": api.task})
    assert r.status_code == 404 and r.json()["error"]["code"] == "AGENT_NOT_FOUND"
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    r = api.post("/v1/projects/nope/runs", json={"agent_id": "A-05", "task_id": "T-1"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"


def test_redirect_over_http(api):
    hang(api.sdk)
    api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task})
    wait_for(api, "A-05.1", lambda r: any(e["kind"] == "rate_limit" for e in r["events"]))
    r = api.post("/v1/projects/demo/runs/A-05.1/redirect", json={"text": "do B instead"})
    assert r.status_code == 202 and r.json()["interrupted"] is True
    run = wait_for(api, "A-05.1", lambda r: sum(e["kind"] == "turn_end" for e in r["events"]) == 2)
    assert run["status"] == "running"
    assert api.sdk.clients[0].prompts[-1] == "do B instead"
    assert api.post("/v1/projects/demo/runs/A-05.1/redirect", json={"text": ""}).status_code == 422


@pytest.mark.parametrize("after_seq", [pytest.param(2**63, id="past-int64"),
                                       pytest.param(99999999999999999999, id="far-past"),
                                       pytest.param(-1, id="negative"),
                                       pytest.param(-(2**63) - 1, id="below-int64")])
def test_run_detail_refuses_an_after_seq_sqlite_cannot_bind(api, after_seq):
    """`after_seq` is a run_event seq and sqlite binds an int as int64: one past either edge raises OverflowError, which
    no handler catches, so the run answers 500. Below zero there is no such seq, and `seq > -1` would answer the whole
    log to a request that named one. Both ends are a bad request instead: a 422 that names the field."""
    rid = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": api.task}).json()["id"]
    r = api.get(f"/v1/projects/demo/runs/{rid}", params={"after_seq": after_seq})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert any(d.startswith("query.after_seq: ") for d in err["details"]), err["details"]
