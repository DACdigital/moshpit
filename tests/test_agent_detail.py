"""One agent's configuration and prompt, read only, and no prompt text on the other ways out.

Every secret here is made up. The home path is the one of the user who runs the tests."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.agent_view import CUT, TEXT_MAX
from moshpit.api import create_app
from moshpit.privacy import safe_text
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK
from tests.run_env import FakeGate, OkAdapter
from tests.waiting import until

HOME = str(Path.home())
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIfakefakefake\n-----END RSA PRIVATE KEY-----"
# (text in a repo file, the part that must never be shown)
SECRETS = [
    ("key sk-FAKE0000000000", "sk-FAKE0000000000"),
    ("aws AKIAFAKEFAKEFAKE0000", "AKIAFAKEFAKEFAKE0000"),
    ("Authorization: Bearer fakebearer123456", "fakebearer123456"),
    ("jwt eyJmYWtl.eyJmYWtl.c2lnbmF0dXJl", "c2lnbmF0dXJl"),
    ("run DEPLOY_ENV=fakeenvvalue now", "fakeenvvalue"),
    ("password: fakepass123", "fakepass123"),
    ('client_secret = "fake secret value"', "fake secret value"),
    ("clone https://bob:fakeurlpass@example.com/x.git", "fakeurlpass"),
    ("opaque 0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
    (PEM, "MIIfakefakefake"),
    (f"notes in {HOME}/private/notes.md", HOME),
]
PLANTED = "\n".join(text for text, _ in SECRETS)


def _plant(repo: Path) -> None:
    """Secrets and a home path in the role file, the agent file and a rule file of the project."""
    moshpit = repo / ".moshpit"
    for rel, mark in (("roles/backend-dev.md", "ROLE-MARK"), ("agents/A-05.md", "ADDITION-MARK"),
                      ("rules/process.md", "RULE-MARK")):
        f = moshpit / rel
        f.write_text(f"{f.read_text()}\n{mark}\n{PLANTED}\n")


def _hidden(text: str) -> None:
    for _, secret in SECRETS:
        assert secret not in text, secret


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "db" / "api.db")
    sdk = FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        c.sdk, c.repo, c.data = sdk, repo, tmp_path / "data"
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        _plant(repo)
        assert c.post("/v1/projects/demo/sync").status_code == 200
        yield c


def detail(api, aid="A-05"):
    r = api.get(f"/v1/projects/demo/agents/{aid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_detail_shows_configuration(api):
    d = detail(api)
    assert d["id"] == "A-05" and d["role"]["id"] == "backend-dev" and d["role"]["name"] == "Backend developer"
    assert d["model"] == "sonnet" and d["seat"] == "Claude seat" and d["mode"] == "build"
    assert "Read" in d["tools"]["allow"] and "Bash(git push*)" in d["tools"]["deny"]
    assert d["mcp_servers"] == []
    assert d["limits"]["max_sessions_per_task"] == 3 and "warn_at" in d["limits"]
    assert d["worktree"] is None and d["session"] is None


def test_detail_shows_the_prompt_without_secrets(api):
    d = detail(api)
    prompt = d["prompt"]
    assert "ROLE-MARK" in prompt["role"] and "ADDITION-MARK" in prompt["additions"]
    assert any("RULE-MARK" in r["body"] for r in prompt["rules"])
    for mark in ("ROLE-MARK", "ADDITION-MARK", "RULE-MARK", "You work as a moshpit agent", "Bash you may run"):
        assert mark in prompt["system"], mark
    _hidden(json.dumps(d, ensure_ascii=False).replace("\\n", "\n"))


def test_system_prompt_is_the_one_a_run_gets(api):
    task = api.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
    r = api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": task})
    assert r.status_code == 201, r.text
    until(lambda: api.sdk.clients, "the worker client")
    sent = api.sdk.clients[0].options.system_prompt["append"]
    assert "ROLE-MARK" in sent and "sk-FAKE0000000000" in sent  # the agent gets the text as it is
    d = detail(api)
    assert d["prompt"]["system"] == safe_text(sent, secrets=True)
    assert d["worktree"]["task_id"] == task and d["worktree"]["branch"]
    assert not d["worktree"]["path"].startswith("/") and HOME not in d["worktree"]["path"]
    assert d["session"]["run_id"] == "A-05.1" and d["session"]["started_at"]


def _sql(api, query, *args):
    conn = db.connect(api.app.state.db_path)
    try:
        conn.execute(query, args)
        conn.commit()
    finally:
        conn.close()


def test_every_configuration_text_is_cleaned(api):
    secret = "API_TOKEN=fakevalue"
    _sql(api, "UPDATE role SET name = ?, purpose = ? WHERE id = 'backend-dev'", secret, secret)
    setup = {"tools": {"allow": [f"Bash({secret} curl*)"], "deny": [f"Read({HOME}/private)"]}, "mcp_servers": [secret],
             "model": secret}
    _sql(api, "UPDATE agent SET setup = ?, task_id = 'T-1' WHERE id = 'A-05'", json.dumps(setup))
    api.post("/v1/projects/demo/tasks", json={"title": "Add add()"})
    _sql(api, "UPDATE task SET branch = ?, worktree_path = '/srv/elsewhere/T-1' WHERE id = 'T-1'", secret)
    d = detail(api)
    text = json.dumps(d)
    assert "fakevalue" not in text and HOME not in text and "/srv/" not in text
    assert d["worktree"]["path"] == "T-1"  # outside the repo: the folder name only


@pytest.mark.parametrize(("config", "seat"), [
    ({"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}, "API key"),
    ({"auth": {"mode": "nonsense"}}, "unknown: integrations.yaml needs a fix"),
])
def test_seat_follows_the_auth_setting_and_never_shows_the_key(api, monkeypatch, config, seat):
    monkeypatch.setenv("MOSHPIT_PRODUCT_KEY", "fakeproductkey")
    api.data.mkdir(exist_ok=True)
    (api.data / "integrations.yaml").write_text(json.dumps({"demo": config}))
    d = detail(api)
    assert d["seat"] == seat and "fakeproductkey" not in json.dumps(d)


def test_a_local_model_is_named_with_its_endpoint(api):
    _sql(api, "UPDATE agent SET model = 'local:box/qwen' WHERE project_id = 'demo' AND id = 'A-05'")
    d = detail(api)
    assert d["seat"] == "Local model on box" and d["runs_on"] == "local:box" and d["model"] == "local:box/qwen"


@pytest.mark.parametrize(("url", "code"), [("/v1/projects/demo/agents/A-99", "AGENT_NOT_FOUND"),
                                           ("/v1/projects/nope/agents/A-05", "PROJECT_NOT_FOUND")])
def test_unknown_agent_or_project(api, url, code):
    r = api.get(url)
    assert r.status_code == 404 and r.json()["error"]["code"] == code


@pytest.mark.parametrize("call", [
    lambda api: api.get("/v1/projects/demo"),
    lambda api: api.post("/v1/projects/demo/sync"),
    lambda api: api.get("/v1/projects/demo/agents"),
], ids=["project", "sync", "agents"])
def test_other_routes_give_no_prompt_text(api, call):
    r = call(api)
    assert r.status_code == 200, r.text
    for planted in ("ROLE-MARK", "ADDITION-MARK", "sk-FAKE0000000000", HOME + "/private"):
        assert planted not in r.text, planted


@pytest.mark.parametrize("text", [
    "a" * 200_000, "A=" * 100_000, "eyJ-" * 50_000, "password" * 25_000, "-" * 200_000,
    "-----BEGIN PRIVATE KEY-----" * 8_000, "://" * 60_000, "_token= " * 25_000,
], ids=["run", "assign", "jwt", "word", "dashes", "pem", "scheme", "empty-value"])
def test_cleaning_large_hostile_text_ends(text):
    """The per-test timeout is the check: a quadratic pattern does not end in time on these."""
    safe_text(text, secrets=True)


def test_the_cut_leaves_no_half_of_a_key(api):
    head = "kept\n"
    _sql(api, "UPDATE role SET prompt = ? WHERE id = 'backend-dev'",
         head + " " * (TEXT_MAX - len(head) - 8) + "sk-FAKE0000000000")  # the cap falls inside the key
    assert detail(api)["prompt"]["role"] == head + CUT


def test_a_huge_file_is_cut_at_a_line(api):
    role = api.repo / ".moshpit" / "roles" / "backend-dev.md"
    role.write_text(role.read_text() + "plain words\n" * 20_000 + "LAST-LINE\n")
    assert api.post("/v1/projects/demo/sync").status_code == 200
    text = detail(api)["prompt"]["role"]
    assert "LAST-LINE" not in text and text.endswith("plain words\n" + CUT)
