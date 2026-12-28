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
    # the value runs to the next space, whatever it holds
    ("password: fake,tailpart1", "tailpart1"), ("password: fake;tailpart2", "tailpart2"),
    ("password: fa'tailpart3", "tailpart3"), ('API_TOKEN=fa"tailpart4', "tailpart4"),
    ("API_TOKEN=fake,tailpart5", "tailpart5"), ('password: "fa\\"tailpart6"', "tailpart6"),
    ('password: "fake words"tailpart7', "tailpart7"), ("password: `fakebt123`", "fakebt123"),
    # the login of a URL runs to the last @
    ("https://bob:pa@sstail8@example.com/x", "sstail8"), ("https://bob:pa/sstail9@example.com/x", "sstail9"),
    ('https://bob:pa"sstail10@example.com/x', "sstail10"),
    # names, one row for each word and prefix
    ("token: fakeword1", "fakeword1"), ("secret: fakeword2", "fakeword2"), ("passwd: fakeword3", "fakeword3"),
    ("apikey: fakeword4", "fakeword4"), ("signing_key: fakeword5", "fakeword5"), ("my-key: fakeword6", "fakeword6"),
    ("accessToken: fakeword7", "fakeword7"), ("clientSecret: fakeword8", "fakeword8"),
    ('"clientSecret": "fakeword9"', "fakeword9"), ("secretKey: fakeword10", "fakeword10"),
    ("dbPassword=fakeword11", "fakeword11"), ("DB_PASS: fakeword12", "fakeword12"), ("pwd=fakeword13", "fakeword13"),
    ("passphrase: fakeword14", "fakeword14"), ("**password**: fakeword15", "fakeword15"),
    ("`API_TOKEN`: fakeword16", "fakeword16"), ("password:\n  fakeword17", "fakeword17"),
    ("run --password fakeword18", "fakeword18"), ("run --token fakeword19", "fakeword19"),
    ("Authorization: Basic fakeword20", "fakeword20"), ("Authorization: token fakeword21", "fakeword21"),
    ("sk_" + "live_" + "FAKE" * 4 + "0000", "FAKE" * 4 + "0000"),  # in parts: no literal for the secret scan
    ("rk_" + "live_" + "FAKE" * 4 + "0001", "FAKEFAKE0001"),
    ("ASIAFAKEFAKEFAKE0002", "ASIAFAKEFAKEFAKE0002"), ("AIza" + "FAKE" * 8, "AIza" + "FAKE" * 8),
    ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nfakepgpbody\n-----END PGP PRIVATE KEY BLOCK-----", "fakepgpbody"),
    # a home path after _ - > <
    (f"_{HOME}/notes_", HOME), (f"-{HOME}/x", HOME), ("2>/home/alex/log", "alex"), ("</home/alex/log", "alex"),
    ("_/Users/alex/notes_", "alex"), ("sessionKey: fakeword22", "fakeword22"),
    ("secretkey: fakeword23", "fakeword23"), ("accesskey=fakeword24", "fakeword24"),
    ("privatekey: fakeword25", "fakeword25"),
    # after a listed name the rest of the line is hidden, whatever its form
    ('password := "fakeval12"', "fakeval12"), ("password => 'fakeval13'", "fakeval13"),
    ("password == fakeval14", "fakeval14"), ("token: Bearer fakev", "fakev"), ("token: Basic fakeval15", "fakeval15"),
    ("Authorization: ApiKey fakeval16", "fakeval16"),
    ('Authorization: Digest username="a", response=fakeval17', "fakeval17"),
    ("Proxy-Authorization: ApiKey fakeval18", "fakeval18"), ("password: !!str fakeval19", "fakeval19"),
    ("password: two words fakeval20", "fakeval20"),
    # and the next line, when nothing but block marks follows the name
    ("token: |\n  fakeval21", "fakeval21"), ("password: >-\n  fakeval22", "fakeval22"),
    ("password:\r\n  fakeval23", "fakeval23"), ("password:\n\n  fakeval24", "fakeval24"),
    ("Authorization:\n  ApiKey fakeval25", "fakeval25"), ("password: |2+\n\n \n  fakeval26", "fakeval26"),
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


def test_the_step_is_shown_and_cleaned(api):
    """The card cuts a step of several lines to what it shows; the dialog shows the whole of it, cleaned like
    every other text of the answer."""
    _sql(api, "UPDATE agent SET step = ? WHERE project_id = 'demo' AND id = 'A-05'", "checking the shelf labels")
    assert detail(api)["step"] == "checking the shelf labels"
    _sql(api, "UPDATE agent SET step = ? WHERE project_id = 'demo' AND id = 'A-05'",
         "API_TOKEN=fakevalue\nwhile the shelf count runs")
    assert detail(api)["step"] == "API_TOKEN=<secret>\nwhile the shelf count runs"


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


@pytest.mark.parametrize(("text", "secret"), SECRETS,
                         ids=[text.replace(HOME, "HOME").replace("\n", " ") for text, _ in SECRETS])
def test_a_recognised_secret_is_hidden_whole(text, secret):
    """Each row alone, so no other row can hide it by accident."""
    assert secret not in safe_text(text, secrets=True)


def test_a_home_outside_the_usual_folders_is_hidden_too(monkeypatch):
    monkeypatch.setenv("HOME", "/srv/people/zed")
    assert safe_text("_/srv/people/zed/notes_", secrets=True) == "_~/notes_"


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
    assert d["seat"] == "Local model on box" and d["model"] == "local:box/qwen" and "runs_on" not in d


def test_the_endpoint_the_worktree_and_the_stage_name_are_cleaned(api):
    repo = str(api.repo)
    api.post("/v1/projects/demo/tasks", json={"title": "Add add()"})
    _sql(api, "UPDATE task SET worktree_path = ? WHERE id = 'T-1'", f"{repo}/.worktrees/API_TOKEN=fakevalue")
    _sql(api, "UPDATE agent SET model = 'local:API_TOKEN=fakevalue/qwen', task_id = 'T-1',"
              " stage_name = 'API_TOKEN=fakevalue' WHERE id = 'A-05'")
    d = detail(api)
    assert d["seat"] == "Local model on API_TOKEN=<secret>"
    assert d["worktree"]["path"] == ".worktrees/API_TOKEN=<secret>" and d["stage_name"] == "API_TOKEN=<secret>"


def test_the_last_session_is_the_newest_run(api):
    for n, day in ((1, "2026-01-02"), (2, "2026-01-01")):  # the newer one is stored first
        _sql(api, "INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                  " VALUES ('demo', ?, ?, 'A-05', 'build', 'finished', ?, ?)", f"A-05.{n}", f"u{n}", day, day)
    assert detail(api)["session"]["run_id"] == "A-05.1"


def test_a_long_text_is_cleaned_too(api):
    _sql(api, "UPDATE role SET prompt = ? WHERE id = 'backend-dev'",
         "API_TOKEN=fakevalue\n" + "plain words\n" * 3000)
    text = detail(api)["prompt"]["role"]
    assert "fakevalue" not in text and text.endswith(CUT)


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
    "a://" * 50_000, 'password="\\" ' * 20_000, "--token " * 25_000, "/home/" * 30_000, "Authorization: " * 14_000,
    "password:\n" * 25_000, "token:" + " \n" * 100_000, "token: |" + ">" * 200_000, "password:" + " " * 200_000,
], ids=["run", "assign", "jwt", "word", "dashes", "pem", "scheme", "empty-value", "urls", "open-quotes", "flags",
        "homes", "auth", "names-on-lines", "blank-lines", "block-marks", "spaces"])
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
