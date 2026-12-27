"""GET /discovery/sessions: the Claude Code sessions of a project that the person can pick from. The session store is
a temporary folder, and all content is invented."""

import json
from pathlib import Path

import pytest

from moshpit.sessions.locate import encode_cwd
from tests.flow_env import make_api

MINE = "11111111-1111-4111-8111-111111111111"
OWN = {"sec-fetch-site": "same-origin"}  # a browser GET from moshpit's own page


def write_session(store: Path, repo: Path, sid: str, *records: dict) -> None:
    folder = store / "projects" / encode_cwd(str(repo))
    folder.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "timestamp": "2026-01-01T10:00:00Z", "message": {"content": "SAID-TEXT"}}, *records]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")


@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    f.script.on.update({"analyst": None})
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def listed(f, headers=OWN):
    return f.get("/discovery/sessions", headers=headers)


@pytest.mark.parametrize("where", ["config-dir", "home"])
def test_the_list_gives_metadata_from_the_server_account_store(api, repo, tmp_path, monkeypatch, where):
    f = api
    home = tmp_path / "account"
    monkeypatch.setenv("HOME", str(home))
    if where == "home":
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        store = home / ".claude"
    else:
        store = tmp_path / "config"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(store))
    write_session(store, repo, MINE, {"type": "custom-title", "customTitle": f"Fix {home}/notes"},
                  {"type": "user", "timestamp": "2026-01-01T11:00:00Z", "gitBranch": f"{home}/branch"})

    response = listed(f)
    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert item.pop("bytes") > 0 and item.pop("live") is True
    assert item == {"id": MINE, "title": "Fix ~/notes", "branch": "~/branch", "cwd_rel": "<repo>",
                    "started": "2026-01-01T10:00:00Z", "ended": "2026-01-01T11:00:00Z"}
    assert "SAID-TEXT" not in response.text and str(tmp_path) not in response.text


def test_sessions_of_moshpit_runs_are_not_listed(api, repo, tmp_path, monkeypatch):
    f = api
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    f.ok(f.post("/discovery/messages", {"text": "Start.", "to": "analyst"}), 202)

    def run_sessions():
        return [r["session_id"] for r in f.sql("SELECT session_id FROM run WHERE session_id IS NOT NULL")]

    f.until(run_sessions, "a run with a session")
    for sid in (MINE, *run_sessions()):
        write_session(tmp_path / "config", repo, sid)
    assert [s["id"] for s in listed(f).json()["items"]] == [MINE]


@pytest.mark.parametrize("headers", [
    pytest.param({}, id="not-a-browser"),
    pytest.param({"origin": "https://evil.example"}, id="another-page"),
    pytest.param({"sec-fetch-site": "cross-site"}, id="cross-site"),
])
def test_only_moshpit_own_page_gets_the_list(api, repo, tmp_path, monkeypatch, headers):
    f = api
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    write_session(tmp_path / "config", repo, MINE)
    response = listed(f, headers)
    assert response.status_code == 403 and MINE not in response.text
