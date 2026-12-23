"""The real gate engine behind the workers, with the fake SDK client and the HTTP API."""

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.gates.client import EngineGate, action_string
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK, init_msg, result_msg
from tests.run_env import OkAdapter
from tests.waiting import until

P = "/v1/projects/demo"


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    # The default wiring: the app's own EngineGate.
    assert isinstance(app.state.gate_client, EngineGate)
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), app.state.gate_client,
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        c.sdk = sdk
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        c.task = c.post(f"{P}/tasks", json={"title": "Add add()"}).json()["id"]
        yield c


def script(api, calls):
    """The worker asks the permission callback for each call in turn and records the answers."""
    results = []

    async def behavior(client, text):
        yield init_msg()
        for name, inp in calls:
            results.append(await client.call_tool_gate(name, inp))
        yield result_msg()

    api.sdk.behavior = behavior
    return results


def open_approvals(api):
    return api.get(f"{P}/approvals", params={"status": "open"}).json()["items"]


def start(api, agent="A-05", task=None):
    r = api.post(f"{P}/runs", json={"agent_id": agent, "task_id": task or api.task})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_action_string():
    assert action_string({"tool": "Bash", "input": {"command": "git push"}}) == "Bash(git push)"
    assert action_string({"tool": "Edit", "input": {"file_path": "a.py"}}) == "Edit(a.py)"
    assert action_string({"tool": "ExitPlanMode", "input": {"plan": "x"}}) == "ExitPlanMode"
    assert action_string({"question": "q"}) is None


def test_risky_call_waits_for_a_human_then_continues(api):
    results = script(api, [("Bash", {"command": "npm publish"})])
    rid = start(api)
    ap = until(lambda: open_approvals(api))[0]
    assert ap["gate"] == "risky" and ap["mode"] == "human" and ap["agent_id"] == "A-05"
    assert ap["run_id"] == rid and ap["title"] == "Allow Bash(npm publish)"
    assert ap["payload"]["input"] == {"command": "npm publish"}
    assert not results  # the worker is held at the gate
    r = api.post(f"{P}/approvals/{ap['id']}/decide", json={"outcome": "approve", "note": "ok"})
    assert r.status_code == 200 and r.json()["decider_kind"] == "human"
    until(lambda: results)
    assert isinstance(results[0], PermissionResultAllow)
    until(lambda: any(e["kind"] == "turn_end" for e in api.get(f"{P}/runs/{rid}").json()["events"]))


def test_rejected_call_is_refused_with_the_note(api):
    results = script(api, [("Bash", {"command": "npm publish"})])
    start(api)
    ap = until(lambda: open_approvals(api))[0]
    api.post(f"{P}/approvals/{ap['id']}/decide", json={"outcome": "reject", "note": "not now"})
    until(lambda: results)
    assert isinstance(results[0], PermissionResultDeny) and results[0].message == "not now"


def test_deny_rule_refuses_without_an_approval(api):
    results = script(api, [("Bash", {"command": "rm -rf /tmp/x"})])
    start(api)
    until(lambda: results)
    assert isinstance(results[0], PermissionResultDeny) and "denied" in results[0].message
    assert api.get(f"{P}/approvals").json()["items"] == []
    audit = api.get(f"{P}/audit").json()["items"]
    assert any(e["action"] == "denied gate request" for e in audit)


def test_auto_rule_allows_at_once(api):
    results = script(api, [("WebFetch", {"url": "https://example.com"})])
    start(api)
    until(lambda: results)
    assert isinstance(results[0], PermissionResultAllow)
    items = api.get(f"{P}/approvals").json()["items"]
    assert [(i["status"], i["decider_kind"]) for i in items] == [("approved", "auto")]


def test_question_answer_goes_in_answers_map(api):
    q = {"questions": [{"question": "Which database?", "options": [{"label": "sqlite"}, {"label": "pg"}]}]}
    results = script(api, [("AskUserQuestion", q)])
    start(api)
    ap = until(lambda: open_approvals(api))[0]
    assert ap["gate"] == "stuck" and ap["title"] == "Question: Which database?"
    r = api.post(f"{P}/approvals/{ap['id']}/decide", json={"outcome": "answer", "answer": "sqlite"})
    assert r.status_code == 200 and r.json()["status"] == "answered"
    until(lambda: results)
    assert isinstance(results[0], PermissionResultAllow) and results[0].updated_input["answers"] == {"Which database?": "sqlite"}
    assert results[0].updated_input["questions"] == q["questions"]  # the original input is kept


def test_exit_plan_mode_raises_a_spec_gate_and_approval_moves_the_task(api):
    assert api.post(f"{P}/tasks/{api.task}/transition", json={"to": "spec"}).status_code == 200
    results = script(api, [("ExitPlanMode", {"plan": "1. write add()\n2. test it"})])
    start(api, agent="A-04")
    ap = until(lambda: open_approvals(api))[0]
    assert ap["gate"] == "spec" and ap["task_id"] == api.task and "write add()" in ap["payload"]["plan"]
    status = lambda: next(t for t in api.get(f"{P}/tasks").json()["items"] if t["id"] == api.task)["status"]  # noqa: E731
    assert status() == "spec"
    api.post(f"{P}/approvals/{ap['id']}/decide", json={"outcome": "approve"})
    until(lambda: results)
    assert isinstance(results[0], PermissionResultAllow)
    assert status() == "ready"


def test_gate_error_refuses_instead_of_hanging(api):
    gate = api.app.state.gate_client
    import asyncio

    d = asyncio.run(gate.request_decision("nope", "backend-dev", {}, {"project_id": "demo"}))
    assert d.allow is False and "unknown gate point" in d.message


def test_lead_routes_start_once_and_show_the_digest(api):
    d = api.get(f"{P}/lead/digest").json()["digest"]
    assert d.startswith("# Project digest: Demo (demo)")
    first = api.post(f"{P}/lead").json()
    assert first == {"run_id": "A-01.1", "started": True, "state": "running", "reason": None}
    assert api.post(f"{P}/lead").json() == {**first, "started": False}
    run = until(lambda: (g := api.get(f"{P}/runs/A-01.1").json())["events"] and g)
    assert run["agent_id"] == "A-01"
