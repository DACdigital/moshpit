"""The control MCP server at /mcp: token, tools, deciding rules, audit. Fake SDK, no network."""

import json
import os
import stat

import pytest

from moshpit import control_mcp
from tests.flow_env import MOCKUP, make_api

HOST = {"Host": "127.0.0.1:8765"}  # the transport only accepts local host names


class Mcp:
    """A tiny JSON-RPC client over the TestClient (stateless streamable HTTP, JSON responses)."""

    def __init__(self, f, caller="orchestrator"):
        self.f, self.caller, self.n = f, caller, 0
        self.token = f.c.app.state.mcp_token

    def headers(self, token="", caller=None):
        h = {**HOST, "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
             "Authorization": f"Bearer {token or self.token}"}
        name = self.caller if caller is None else caller
        if name:
            h["X-Moshpit-Caller"] = name
        return h

    def raw(self, method, params=None, **kw):
        self.n += 1
        return self.f.c.post("/mcp", json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
                             headers=self.headers(**kw))

    def call(self, tool, **args):
        """Returns (is_error, data). data is the parsed JSON of the tool, or the error text."""
        r = self.raw("tools/call", {"name": tool, "arguments": args})
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    def ok(self, tool, **args):
        err, data = self.call(tool, **args)
        assert not err, data
        return data


@pytest.fixture
def mc(tmp_path, repo, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f, Mcp(f)


def audit_of(f, actor_type=None):
    items = f.get("/audit", params={"limit": 200}).json()["items"]
    return [e for e in items if actor_type in (None, e["actor_type"])]


def raise_human_gate(f, gate="merge", payload=None):
    r = f.post("/approvals", {"gate": gate, "title": "Please decide", "payload": payload or {}})
    return f.ok(r, 201)


# token -------------------------------------------------------------------------------------------

def test_token_is_required(mc):
    f, m = mc
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    h = m.headers()
    no_token = {k: v for k, v in h.items() if k != "Authorization"}
    r = f.c.post("/mcp", json=body, headers=no_token)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert f.c.post("/mcp", json=body, headers=m.headers(token="wrong")).status_code == 401
    assert f.c.post("/mcp", json=body, headers={**h, "Authorization": f"Basic {m.token}"}).status_code == 401
    assert f.c.post("/mcp", json=body, headers=h).status_code == 200


def test_token_file_is_made_once_with_mode_600(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    token = control_mcp.load_token(tmp_path / "data")
    f = tmp_path / "data" / "mcp.token"
    assert len(token) == 64 and int(token, 16) >= 0
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert control_mcp.load_token(tmp_path / "data") == token


def test_token_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv(control_mcp.TOKEN_ENV, "from-env")
    assert control_mcp.load_token(tmp_path / "data") == "from-env"
    assert not (tmp_path / "data").exists()
    assert control_mcp.token_ok("Bearer from-env", "from-env")
    assert not control_mcp.token_ok("Bearer from-env2", "from-env")
    assert not control_mcp.token_ok(None, "from-env")


def test_a_missing_token_file_is_made_with_mode_600_and_a_64_hex_token(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    token = control_mcp.load_token(data)
    f = data / "mcp.token"
    assert len(token) == 64 and int(token, 16) >= 0
    assert f.read_text().strip() == token
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_an_existing_empty_token_file_is_replaced_with_mode_600(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    f = data / "mcp.token"
    f.write_text("")
    os.chmod(f, 0o644)
    token = control_mcp.load_token(data)
    assert len(token) == 64 and int(token, 16) >= 0
    assert f.read_text().strip() == token
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_an_existing_non_empty_token_file_is_returned_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    f = data / "mcp.token"
    f.write_text("a" * 64 + "\n")
    assert control_mcp.load_token(data) == "a" * 64
    assert f.read_text() == "a" * 64 + "\n"  # the read path does not rewrite the operator's file


def test_a_dangling_symlink_at_the_token_path_is_refused_and_its_target_is_not_created(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    f = data / "mcp.token"
    target = tmp_path / "target"
    f.symlink_to(target)
    with pytest.raises(RuntimeError) as e:
        control_mcp.load_token(data)
    assert "mcp.token" in str(e.value)
    assert not target.exists()  # the write must not follow the link


def test_a_fifo_at_the_token_path_is_refused_without_blocking(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    os.mkfifo(data / "mcp.token")
    with pytest.raises(RuntimeError):
        control_mcp.load_token(data)  # must not open the FIFO: that blocks forever with no writer


def test_a_directory_at_the_token_path_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv(control_mcp.TOKEN_ENV, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    (data / "mcp.token").mkdir()
    with pytest.raises(RuntimeError):
        control_mcp.load_token(data)


def test_tool_list(mc):
    _, m = mc
    names = {t["name"] for t in m.raw("tools/list").json()["result"]["tools"]}
    assert names == {"list_projects", "get_project", "create_project", "discovery_post", "add_sources",
                     "discovery_chat", "brief", "roadmap", "inbox", "decisions", "proposals", "list_approvals",
                     "get_approval", "draft_answer", "decide", "status", "queue", "usage", "list_runs", "run_log",
                     "stop_run", "resume_run", "kill_the_amps", "audit"}
    assert not any("can_decide" in n for n in names)  # only REST and the UI change that


# reads -------------------------------------------------------------------------------------------

def test_list_and_get_projects(mc):
    _, m = mc
    assert [p["id"] for p in m.ok("list_projects")["items"]] == ["demo"]
    p = m.ok("get_project", project_id="demo")
    assert p["name"] == "Demo" and p["mcp_can_decide"] == 0 and len(p["roles"]) == 16
    err, text = m.call("get_project", project_id="nope")
    assert err and "PROJECT_NOT_FOUND" in text


def test_read_calls_are_not_audited(mc):
    f, m = mc
    before = len(audit_of(f))
    m.ok("list_projects")
    m.ok("get_project", project_id="demo")
    m.ok("status")
    m.ok("status", project_id="demo")
    m.ok("queue")
    m.ok("usage")
    m.ok("list_runs", project_id="demo")
    m.ok("list_approvals", project_id="demo", status="open")
    m.ok("inbox", project_id="demo")
    m.ok("decisions", project_id="demo")
    m.ok("proposals", project_id="demo")
    m.ok("brief", project_id="demo")
    m.ok("roadmap", project_id="demo")
    m.ok("discovery_chat", project_id="demo")
    m.ok("audit", project_id="demo")
    assert len(audit_of(f)) == before and not audit_of(f, "mcp")


def test_status_shows_phase_and_next_step(mc):
    _, m = mc
    s = m.ok("status", project_id="demo")
    assert s["projects"][0]["phase"] == "discovery" and s["next"]["phase"] == "discovery"
    assert "cap" in s["queue"]


# writes ------------------------------------------------------------------------------------------

def test_create_project_through_mcp(mc, tmp_path):
    f, m = mc
    repo = tmp_path / "newrepo"
    p = m.ok("create_project", name="Second", repo_path=str(repo), create_repo=True, project_type=None)
    assert p["id"] == "second" and (repo / ".moshpit").is_dir()
    assert {x["id"] for x in m.ok("list_projects")["items"]} == {"demo", "second"}
    e = [x for x in f.c.get("/v1/projects/second/audit").json()["items"] if x["actor_type"] == "mcp"]
    assert [x["action"] for x in e] == ["mcp create_project"]
    assert e[0]["actor_id"] == "orchestrator" and e[0]["detail"]["args"]["name"] == "Second"
    err, text = m.call("create_project", name="Second", repo_path=str(repo))
    assert err and "PROJECT_EXISTS" in text


def test_discovery_post_starts_the_analyst_and_is_audited(mc):
    f, m = mc
    out = m.ok("discovery_post", project_id="demo", text="A tiny add function.", to="analyst")
    assert out["started"] == ["analyst"]
    f.until(lambda: any(role == "analyst" for role, _ in f.script.calls), "analyst got the message")
    chat = m.ok("discovery_chat", project_id="demo")
    assert any(i.get("text") == "A tiny add function." for i in chat["items"])
    e = audit_of(f, "mcp")
    assert [x["action"] for x in e] == ["mcp discovery_post"]
    assert e[0]["actor_id"] == "orchestrator" and e[0]["detail"]["args"] == {"text": "A tiny add function.", "to": "analyst"}


def test_add_sources_text_and_links_without_fetch(mc):
    f, m = mc
    out = m.ok("add_sources", project_id="demo", links_text="https://example.com/a\nhttps://example.com/b",
               text_sources=["Some notes from the customer."], fetch=False)
    assert len(out["links"]["added"]) == 2 and out["links"]["fetch"] is None
    assert out["texts"][0]["status"] == "fetched"
    assert len(f.get("/discovery/sources").json()["items"]) == 3
    err, _ = m.call("add_sources", project_id="demo")
    assert err
    assert [e["action"] for e in audit_of(f, "mcp")] == ["mcp add_sources"]


def test_long_text_is_cut_in_the_audit(mc):
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["x" * 5000])
    args = audit_of(f, "mcp")[0]["detail"]["args"]
    assert len(args["text_sources"][0]) < 400 and "5000 chars" in args["text_sources"][0]


def test_caller_name_default_and_limit(mc):
    f, m = mc
    m.caller = ""
    m.ok("add_sources", project_id="demo", text_sources=["one"])
    m.caller = "n" * 200
    m.ok("add_sources", project_id="demo", text_sources=["two"])
    ids = [e["actor_id"] for e in audit_of(f, "mcp")]
    assert ids == ["n" * 80, "mcp"]


# approvals ---------------------------------------------------------------------------------------

def test_decide_is_refused_by_default_on_human_gates_and_po_questions(mc):
    f, m = mc
    merge = raise_human_gate(f)
    q = raise_human_gate(f, "question", {"blocking": True, "question": "Which colour?"})
    lead = f.ok(f.post("/approvals", {"gate": "spec", "title": "A spec", "action": "x"}), 201)
    for a, outcome in ((merge, "approve"), (q, "answer"), (lead, "approve")):
        err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome=outcome, reason="looks fine",
                           answer="Blue" if outcome == "answer" else None)
        assert err and "MCP_DECIDE_OFF" in text
        assert f.get(f"/approvals/{a['id']}").json()["status"] == "open"
    refused = [e for e in audit_of(f, "mcp") if e["action"] == "refused mcp decide"]
    assert len(refused) == 3 and refused[0]["actor_id"] == "orchestrator" and refused[0]["detail"]["gate"] in ("merge", "question", "spec")


def test_decide_works_when_a_human_turned_it_on(mc):
    f, m = mc
    a = raise_human_gate(f)
    assert f.get("/mcp-can-decide").json() == {"mcp_can_decide": False}
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    assert m.ok("get_project", project_id="demo")["mcp_can_decide"] == 1
    err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="  ")
    assert err and "REASON_REQUIRED" in text
    assert f.get(f"/approvals/{a['id']}").json()["status"] == "open"
    done = m.ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked the diff.",
                note="ok")
    assert done["status"] == "approved" and done["decider_kind"] == "mcp" and done["decided_by"] == "orchestrator"
    e = [x for x in audit_of(f, "mcp") if x["action"] == "approved approval"]
    assert len(e) == 1 and e[0]["actor_id"] == "orchestrator"
    assert e[0]["detail"] == {"decider_kind": "mcp", "note": "ok", "reason": "Checked the diff."}
    e = [x for x in audit_of(f, "mcp") if x["action"] == "mcp decide"]
    assert e[0]["detail"]["args"]["reason"] == "Checked the diff."
    # a human can still overturn it
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "no"}))


def test_decide_reports_an_unreadable_accepted_file_in_the_reply_and_phases_on(mc):
    f, m = mc
    f.sign_discovery()

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, None)

    f.script.on["designer"] = designer
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: f.get("/design").json()["versions"][0]["screens"], "v1")
    a = f.ok(f.post("/design/approve", {"version": 1}), 201)["approval"]
    (f.repo / ".moshpit/design/accepted").mkdir()  # a directory where the file should be
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    done = m.ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked the design.",
                note="Go with the blue header.")
    assert done["status"] == "approved" and done["decider_kind"] == "mcp"
    assert "accepted cannot be read" in done["effects"]["accepted_error"]
    assert done["effects"]["decision"] and str(f.repo) not in json.dumps(done)
    assert f.phase()["build"] == "active"


def test_decide_answers_a_po_question_when_allowed(mc):
    f, m = mc
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    q = raise_human_gate(f, "question", {"blocking": False, "question": "Which colour?"})
    done = m.ok("decide", project_id="demo", approval_id=q["id"], outcome="answer", answer="Blue", reason="Brand colour")
    assert done["status"] == "answered" and done["answer"] == "Blue"


def test_turning_it_off_again_and_the_setting_is_audited_as_human(mc):
    f, m = mc
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": False}))
    a = raise_human_gate(f)
    err, text = m.call("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="x")
    assert err and "MCP_DECIDE_OFF" in text
    e = [x for x in audit_of(f) if x["action"] == "changed mcp_can_decide"]
    assert len(e) == 2 and {x["actor_type"] for x in e} == {"human"}


def test_draft_answer_leaves_the_approval_open(mc):
    f, m = mc
    q = raise_human_gate(f, "question", {"blocking": True, "question": "Which colour?"})
    out = m.ok("draft_answer", project_id="demo", approval_id=q["id"], text="I suggest blue.")
    assert out["status"] == "open" and out["draft_answer"]["text"] == "I suggest blue."
    assert out["draft_answer"]["by"] == "orchestrator"
    got = f.get(f"/approvals/{q['id']}").json()  # the UI reads the same field
    assert got["status"] == "open" and got["answer"] is None and got["draft_answer"]["text"] == "I suggest blue."
    assert m.ok("get_approval", project_id="demo", approval_id=q["id"])["draft_answer"]["text"] == "I suggest blue."
    assert [a["id"] for a in m.ok("list_approvals", project_id="demo", status="open")["items"]] == [q["id"]]
    assert [e["action"] for e in audit_of(f, "mcp")] == ["mcp draft_answer"]
    m.ok("draft_answer", project_id="demo", approval_id=q["id"], text="Better: green.")  # the last draft wins
    assert f.get(f"/approvals/{q['id']}").json()["draft_answer"]["text"] == "Better: green."
    f.ok(f.decide(q["id"], "answer", answer="Red"))
    err, text = m.call("draft_answer", project_id="demo", approval_id=q["id"], text="late")
    assert err and "APPROVAL_NOT_OPEN" in text


def test_list_approvals_filters(mc):
    f, m = mc
    a = raise_human_gate(f)
    q = raise_human_gate(f, "question", {"blocking": False})
    assert {x["id"] for x in m.ok("list_approvals", project_id="demo")["items"]} == {a["id"], q["id"]}
    assert [x["id"] for x in m.ok("list_approvals", project_id="demo", inbox_only=True)["items"]] == [q["id"]]
    assert [x["id"] for x in m.ok("inbox", project_id="demo")["questions"]] == [q["id"]]
    f.ok(f.decide(a["id"]))
    assert [x["id"] for x in m.ok("list_approvals", project_id="demo", status="approved")["items"]] == [a["id"]]


# runs --------------------------------------------------------------------------------------------

def test_runs_log_stop_and_kill(mc):
    f, m = mc
    m.ok("discovery_post", project_id="demo", text="go", to="analyst")
    f.until(lambda: f.get("/runs").json()["items"], "a run")
    rid = f.get("/runs").json()["items"][0]["id"]
    log = m.ok("run_log", project_id="demo", run_id=rid, limit=1)
    assert log["id"] == rid and len(log["events"]) <= 1
    assert [r["id"] for r in m.ok("list_runs", project_id="demo")["items"]] == [rid]
    out = m.ok("kill_the_amps")
    assert set(out) == {"stopped", "dropped_from_queue"}
    with f.c.app.state.flow.conn() as c:
        rows = c.execute("SELECT project_id, actor_id FROM audit_event WHERE action = 'mcp kill_the_amps'").fetchall()
    assert {r["project_id"] for r in rows} >= {None} and {r["actor_id"] for r in rows} == {"orchestrator"}
    err, text = m.call("stop_run", project_id="demo", run_id="R-999")
    assert err and "RUN_NOT_ACTIVE" in text


def test_audit_tool_reads_the_log(mc):
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["one"])
    items = m.ok("audit", project_id="demo", limit=5)["items"]
    assert items[0]["action"] == "mcp add_sources" and items[0]["actor_type"] == "mcp"
