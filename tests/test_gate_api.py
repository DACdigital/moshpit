import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.gates import approvals

from .conftest import run_git

LEAD, DEV = "A-01", "A-05"


def lead_conn(client):
    return db.connect(client.app.state.db_path)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        yield c


@pytest.fixture
def project(client, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 201, r.text
    return "/v1/projects/demo"


def raise_gate(client, base, gate="spec", **kw):
    r = client.post(f"{base}/approvals", json={"gate": gate, "title": "t", **kw})
    assert r.status_code == 201, r.text
    return r.json()


def test_no_request_can_raise_a_gate(client, project):
    """Only moshpit's own code raises a gate; the API lists, reads and decides them."""
    r = client.post(f"{project}/approvals", json={"gate": "merge", "title": "Merge feat/x", "payload": {"branch": "feat/x"}})
    assert r.status_code == 405, r.text
    assert client.get(f"{project}/approvals").json()["items"] == []


def test_raise_get_and_list(client, project):
    out = raise_gate(client, project, "spec", agent_id=DEV, payload={"a": 1})
    aid = out["id"]
    assert out["status"] == "open" and out["mode"] == "human"
    assert client.get(f"{project}/approvals/{aid}").json() == out
    assert out["payload"] == {"a": 1}
    assert [a["id"] for a in client.get(f"{project}/approvals?status=open").json()["items"]] == [aid]
    assert client.get(f"{project}/approvals/AP-99").status_code == 404


def test_template_deny_rule_through_api(client, project):
    r = client.post(f"{project}/approvals", json={"gate": "risky", "title": "t", "agent_id": DEV,
                                                  "action": "Bash(rm -rf /tmp/x)"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "GATE_DENIED" and r.json()["error"]["message"]
    out = raise_gate(client, project, "risky", agent_id=DEV, action="WebFetch(https://x.y)")
    assert out["status"] == "approved" and out["decider_kind"] == "auto"


def test_decide_human_and_errors(client, project):
    aid = raise_gate(client, project)["id"]
    r = client.post(f"{project}/approvals/{aid}/decide", json={"outcome": "approve"})
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["decider_kind"] == "human"
    r = client.post(f"{project}/approvals/{aid}/decide", json={"outcome": "reject"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "APPROVAL_NOT_OPEN"
    r = client.post(f"{project}/approvals/{aid}/decide", json={"outcome": "maybe"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_autonomy_lead_decides_human_reverses(client, project):
    r = client.put(f"{project}/autonomy", json={"autonomy": "autonomous"})
    assert r.status_code == 200 and r.json()["changed"] and r.json()["committed"]
    assert client.get(f"{project}/autonomy").json() == {"autonomy": "autonomous"}
    out = raise_gate(client, project, "spec", agent_id=DEV)
    aid = out["id"]
    assert out["mode"] == "lead" and out["configured_mode"] == "human"
    # The public API cannot claim to be the lead, with or without a reason.
    for body in ({"outcome": "approve", "decider_kind": "lead", "decider_id": LEAD},
                 {"outcome": "approve", "decider_kind": "lead", "decider_id": LEAD, "note": "ok"}):
        r = client.post(f"{project}/approvals/{aid}/decide", json=body)
        assert r.status_code == 403 and r.json()["error"]["code"] == "LEAD_SESSION_ONLY"
    assert client.get(f"{project}/approvals/{aid}").json()["status"] == "open"
    # The lead decides from its own session (moshpit_decide), which calls approvals.decide.
    with lead_conn(client) as conn:
        out = approvals.decide(conn, None, "demo", aid, "approve", decider_kind="lead", decider_id=LEAD, note="ok")
    assert out["decider_kind"] == "lead"
    r = client.post(f"{project}/approvals/{aid}/reverse", json={"note": "no"})
    assert r.status_code == 200 and r.json()["status"] == "reversed"


def test_take_over_and_escalate(client, project):
    client.put(f"{project}/autonomy", json={"autonomy": "autonomous"})
    a = raise_gate(client, project, agent_id=DEV)["id"]
    b = raise_gate(client, project, agent_id=DEV)["id"]
    r = client.post(f"{project}/approvals/{a}/take-over")
    assert r.json()["mode"] == "human"
    r = client.post(f"{project}/approvals/{b}/escalate", json={"decider_id": LEAD, "note": "ask a human"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "LEAD_SESSION_ONLY"
    with lead_conn(client) as conn:
        out = approvals.escalate(conn, None, "demo", b, decider_id=LEAD, note="ask a human")
    assert out["escalated"] == 1 and out["mode"] == "human"


def test_switch_back_to_supervised_returns_open_lead_decisions(client, project):
    client.put(f"{project}/autonomy", json={"autonomy": "autonomous"})
    a = raise_gate(client, project, agent_id=DEV)["id"]
    r = client.put(f"{project}/autonomy", json={"autonomy": "supervised"})
    assert r.json()["returned_to_human"] == [a]
    assert client.get(f"{project}/approvals/{a}").json()["mode"] == "human"
    assert client.put(f"{project}/autonomy", json={"autonomy": "supervised"}).json()["changed"] is False
    assert client.put(f"{project}/autonomy", json={"autonomy": "x"}).status_code == 422


def test_autonomy_is_audited_and_committed(client, project, repo):
    client.put(f"{project}/autonomy", json={"autonomy": "autonomous"})
    items = client.get(f"{project}/audit").json()["items"]
    ev = next(e for e in items if e["action"] == "changed autonomy")
    assert ev["detail"]["from"] == "supervised" and ev["detail"]["to"] == "autonomous"
    assert "autonomy: autonomous" in (repo / ".moshpit" / "gates.yaml").read_text()
    assert run_git(repo, "log", "-1", "--format=%s") == "moshpit: set autonomy to autonomous"
    # a resync keeps the setting
    client.post(f"{project}/sync")
    assert client.get(f"{project}/autonomy").json()["autonomy"] == "autonomous"


def test_preview(client, project):
    r = client.get(f"{project}/gates/preview", params={"gate": "risky", "role": "backend-dev",
                                                       "action": "Bash(git push origin main)"})
    assert r.status_code == 200
    body = r.json()
    assert body["decider"] == "human" and body["configured_mode"] == "human" and body["level"] == 2
    r = client.get(f"{project}/gates/preview", params={"gate": "risky", "role": "backend-dev",
                                                       "action": "Bash(rm -rf x)"})
    assert r.json()["decider"] == "deny"
    r = client.get(f"{project}/gates/preview", params={"gate": "spec", "autonomy": "autonomous"})
    assert r.json()["decider"] == "lead" and r.json()["autonomy"] == "autonomous"
    r = client.get(f"{project}/gates/preview", params={"gate": "spec", "role": "lead", "autonomy": "autonomous"})
    assert r.json()["decider"] == "deny" and r.json()["refused"]
    assert client.get(f"{project}/gates/preview", params={"gate": "nope"}).status_code == 422
    assert client.get("/v1/projects/zzz/gates/preview", params={"gate": "spec"}).status_code == 404


def test_task_transition_endpoint(client, project):
    t = client.post(f"{project}/tasks", json={"title": "x"}).json()["id"]
    url = f"{project}/tasks/{t}/transition"
    assert client.post(url, json={"to": "ready"}).json()["error"]["code"] == "BAD_TRANSITION"
    assert client.post(url, json={"to": "spec"}).json()["status"] == "spec"
    assert client.post(url, json={"to": "ready"}).json()["error"]["code"] == "GATE_REQUIRED"
    aid = raise_gate(client, project, "spec", task_id=t)["id"]
    client.post(f"{project}/approvals/{aid}/decide", json={"outcome": "approve"})
    tasks = client.get(f"{project}/tasks").json()["items"]
    assert tasks[0]["status"] == "ready"
    assert client.post(f"{project}/tasks/T-99/transition", json={"to": "spec"}).status_code == 404
    assert client.post(url, json={"to": "cancelled", "note": "drop"}).json()["status"] == "cancelled"


def test_phase_exit_through_api(client, project):
    out = raise_gate(client, project, "phase", title="Approve the brief")
    aid = out["id"]
    assert client.get("/v1/projects/demo").json()["phases"][0]["status"] == "at_gate"
    client.post(f"{project}/approvals/{aid}/decide", json={"outcome": "approve"})
    p = client.get("/v1/projects/demo").json()
    assert p["current_phase"] == "design" and [x["status"] for x in p["phases"]] == ["done", "active", "pending"]
