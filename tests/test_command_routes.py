"""The operator's routes to review and adopt commands: what they show, what they store, and who may call them."""

import contextlib
import hashlib
import json
import re
import socket
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from moshpit import audit, commands, db, sandbox
from moshpit.api import create_app
from tests.waiting import until

LOCAL = "http://127.0.0.1:8787"
OWN = {"origin": LOCAL, "sec-fetch-site": "same-origin"}
LIST = "/v1/projects/p/commands"
ADOPT = "/v1/projects/p/commands/adopt"
TEXT = "uv sync --frozen"
SHA = hashlib.sha256(TEXT.encode()).hexdigest()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "db" / "api.db"


@pytest.fixture
def api(path):
    with TestClient(create_app(path), base_url=LOCAL) as c:
        yield c


@contextlib.contextmanager
def database(path):
    conn = db.connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def add_project(conn: sqlite3.Connection, setup=None, test=None):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, setup_command, test_command, created_at)"
                 " VALUES ('p', 'u-p', 'P', '/r', ?, ?, 't')", (setup, test))


def add_role(conn: sqlite3.Connection, rid: str, eval_command: str):
    conn.execute("INSERT INTO role (project_id, id, uid, name, label, status, created_by, avatar_family, worker, model,"
                 " purpose, mode, tools, eval_command, budget, rule_sets, context, prompt, created_at) VALUES"
                 " ('p', ?, ?, 'R', 'R', 'active', 'human', 'a', 'claude', 'm', 'p', 'build', '{}', ?, '{}', '[]', '{}',"
                 " 'x', 't')", (rid, "u-" + rid, eval_command))


@pytest.fixture
def proposed(api, path):
    with database(path) as conn:
        add_project(conn, setup=TEXT)
        commands.propose(conn, "p", "setup", TEXT, ".moshpit/project.yaml", "c0ffee", "migrated: not approved")


def stored(path, name="setup"):
    with database(path) as conn:
        return commands.get(conn, "p", name)


def test_the_list_shows_the_proposal_the_operator_would_adopt(api, proposed):
    body = api.get(LIST, headers={"sec-fetch-site": "same-origin"}).json()  # a browser GET sends no Origin
    [p] = body["proposals"]
    assert (p["name"], p["text"], p["sha256"], p["argv"], p["shell"]) == \
        ("setup", TEXT, SHA, ["uv", "sync", "--frozen"], False)
    assert (p["source_file"], p["source_commit"]) == (".moshpit/project.yaml", "c0ffee")
    assert body["skipped"] == []


def test_an_old_value_that_cannot_be_a_command_is_listed_as_skipped(api, path):
    long = "x" * (commands.MAX_LINE + 1)
    with database(path) as conn:
        add_project(conn, setup=long, test="pytest {nope}")
        add_role(conn, "Bad_Role", "make eval")
        add_role(conn, "blank", "  ")
        add_role(conn, "shell", "make a && make b")  # a command through sh -c: not refused
    body = api.get(LIST, headers=OWN).json()
    assert body["proposals"] == []
    assert [(s["name"], s["text"], s["code"]) for s in body["skipped"]] == [
        ("setup", long, "TOO_LONG"),
        ("test", "pytest {nope}", "UNKNOWN_PLACEHOLDER"),
        ("eval:Bad_Role", "make eval", "UNKNOWN_COMMAND"),
    ]
    assert all(s["reason"] for s in body["skipped"])


def test_a_refused_old_value_is_not_listed_once_the_command_has_a_proposal_or_is_set(api, path):
    with database(path) as conn:
        add_project(conn, setup="a {nope}", test="b {nope}")
        commands.set(conn, "p", "setup", ["make"], by="po")
        commands.propose(conn, "p", "test", "make test", None, None, "r")
    assert api.get(LIST, headers=OWN).json()["skipped"] == []


def test_adopt_stores_the_shown_command_and_names_a_person(api, path, proposed):
    r = api.post(ADOPT, json={"name": "setup", "sha256": SHA}, headers=OWN)
    assert r.status_code == 200, r.text
    assert r.json() == {"name": "setup", "argv": ["uv", "sync", "--frozen"]}
    assert stored(path) == ["uv", "sync", "--frozen"]
    assert api.get(LIST, headers=OWN).json()["proposals"] == []
    with database(path) as conn:
        [event] = [e for e in audit.list_events(conn, "p")[0] if e["action"] == "command.adopted"]
    assert event["actor_type"] == "human"


@pytest.mark.parametrize("url, body, status, code", [
    (ADOPT, {"name": "setup", "sha256": "0" * 64}, 409, "PROPOSAL_CHANGED"),
    (ADOPT, {"name": "test", "sha256": SHA}, 404, "NO_PROPOSAL"),
    (ADOPT, {"name": "nope", "sha256": SHA}, 422, "UNKNOWN_COMMAND"),
    (ADOPT, {"name": "setup"}, 422, "VALIDATION_ERROR"),
    (ADOPT, {"name": "setup", "sha256": "\ud800"}, 422, "VALIDATION_ERROR"),
    (ADOPT, {"name": "setup", "sha256": "z" * 64}, 422, "VALIDATION_ERROR"),
    (ADOPT, {"name": "setup", "sha256": SHA + "0"}, 422, "VALIDATION_ERROR"),
    ("/v1/projects/other/commands/adopt", {"name": "setup", "sha256": SHA}, 404, "PROJECT_NOT_FOUND"),
])
def test_a_refused_adoption_stores_nothing(api, path, proposed, url, body, status, code):
    # json.dumps writes a lone surrogate as its escape, as a hand-made request would
    r = api.post(url, content=json.dumps(body), headers={**OWN, "content-type": "application/json"})
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text
    assert stored(path) is None


def test_a_refused_adoption_says_what_to_do(api, proposed):
    r = api.post(ADOPT, json={"name": "setup", "sha256": "0" * 64}, headers=OWN)
    assert r.json()["error"]["details"] == ["reload the project commands and review the new text"]


def test_adopting_twice_says_it_is_adopted(api, proposed):
    api.post(ADOPT, json={"name": "setup", "sha256": SHA}, headers=OWN)
    r = api.post(ADOPT, json={"name": "setup", "sha256": SHA}, headers=OWN)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "PROPOSAL_ADOPTED")


def test_the_list_of_an_unknown_project_is_not_found(api):
    r = api.get("/v1/projects/other/commands", headers=OWN)
    assert (r.status_code, r.json()["error"]["code"]) == (404, "PROJECT_NOT_FOUND")


@pytest.mark.parametrize("headers, code", [
    ({}, "FOREIGN_ORIGIN"),  # curl, a script, a tool: neither Origin nor Sec-Fetch-Site
    ({"authorization": "Bearer x"}, "FOREIGN_ORIGIN"),
    ({"origin": "http://evil.example"}, "FOREIGN_ORIGIN"),
    ({"origin": "null"}, "FOREIGN_ORIGIN"),
    ({"origin": LOCAL, "sec-fetch-site": "cross-site"}, "FOREIGN_ORIGIN"),
    ({"sec-fetch-site": "same-site"}, "FOREIGN_ORIGIN"),
    ({"host": "evil.example", "origin": "http://evil.example", "sec-fetch-site": "same-origin"}, "FOREIGN_HOST"),
])
@pytest.mark.parametrize("method, url", [("GET", LIST), ("POST", ADOPT)])
def test_only_the_local_ui_may_call(api, path, proposed, method, url, headers, code):
    r = api.request(method, url, json={"name": "setup", "sha256": SHA} if method == "POST" else None, headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (403, code), r.text
    assert TEXT not in r.text
    assert stored(path) is None


BLOCKED = ("Agents run without the sandbox, so commands cannot be accepted. "
           "Start moshpit with the sandbox on.")


def test_without_the_bash_sandbox_nothing_is_adopted_and_the_list_says_why(api, path, proposed, monkeypatch):
    assert api.get(LIST, headers=OWN).json()["blocked"] is None
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    r = api.post(ADOPT, json={"name": "setup", "sha256": SHA}, headers=OWN)
    assert (r.status_code, r.json()["error"]["code"], r.json()["error"]["message"]) == (403, "SANDBOX_OFF", BLOCKED)
    assert stored(path) is None
    body = api.get(LIST, headers=OWN).json()
    assert body["blocked"] == BLOCKED
    assert [p["text"] for p in body["proposals"]] == [TEXT]


def test_only_the_operator_routes_adopt_or_set_a_command():
    """Neither the control MCP nor the worker MCP has a way in: no other module calls the two store writers."""
    src = Path(commands.__file__).parent
    uses = re.compile(r"\bcommands\.(adopt|set)\b|from moshpit\.commands import[^\n]*\b(adopt|set)\b"
                      r"|(INTO|UPDATE)\s+project_command\b")
    found = {str(f.relative_to(src)) for f in src.rglob("*.py")
             if f.name != "commands.py" and uses.search(f.read_text())}
    assert found == {"command_routes.py"}


# Run with python3 inside the sandbox: the request the UI would send, headers forged.
FORGED = """
import json, sys, urllib.request
base = sys.argv[1]
req = urllib.request.Request(base + "/v1/projects/p/commands/adopt", method="POST",
    data=json.dumps({"name": "setup", "sha256": sys.argv[2]}).encode(),
    headers={"Origin": base, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"})
try:
    print("REACHED", urllib.request.urlopen(req, timeout=10).status)
except OSError as e:
    print("NOT REACHED", e)
"""


def test_a_sandboxed_project_command_cannot_reach_the_adopt_route(path, tmp_path, real_home):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started, "the server to start")
        with database(path) as conn:
            add_project(conn, setup=TEXT)
            commands.propose(conn, "p", "setup", TEXT, None, None, "r")
        work = tmp_path / "work"
        work.mkdir()
        argv = ["python3", "-c", FORGED, f"http://127.0.0.1:{port}", SHA]
        inside = sandbox.run_project_command(argv, kind="test", cwd=work, timeout=60)
        assert inside.returncode == 0 and "NOT REACHED" in inside.stdout, (inside.stdout, inside.stderr, inside.reason)
        assert stored(path) is None
        outside = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert outside.stdout.startswith("REACHED 200"), outside.stdout  # the same request does work from the host
    finally:
        server.should_exit = True
        thread.join(30)
