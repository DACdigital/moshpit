"""L-69: no OS user name, personal name or home path reaches a project repo. All names are invented."""

import subprocess
from pathlib import Path

import pytest

from moshpit import db, privacy
from moshpit.flow import po
from moshpit.flow.gitio import commit_paths
from tests.flow_env import make_api

USER = "alex"


@pytest.fixture
def me(tmp_path, monkeypatch):
    """The invented OS user "alex" with a home dir and a global git identity of their own."""
    home = tmp_path / "home" / USER
    home.mkdir(parents=True)
    gitcfg = tmp_path / "gitconfig"
    gitcfg.write_text(f"[user]\n\tname = {USER}\n\temail = {USER}@example.com\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitcfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(privacy.getpass, "getuser", lambda: USER)
    privacy._warned.clear()
    return home


@pytest.mark.parametrize("value", [None, "", "  ", "alex", "ALEX", "Alex", "alex@example.com", "Alex Smith", "a b"])
def test_personal_actors_become_po(me, value):
    assert privacy.neutral_actor(value) == "po"


@pytest.mark.parametrize("value", ["po", "team-lead", "qa1"])
def test_neutral_actors_are_kept(me, value):
    assert privacy.neutral_actor(value) == value


def test_warns_once(me, caplog):
    with caplog.at_level("WARNING"):
        privacy.neutral_actor("alex")
        privacy.neutral_actor("alex")
    assert len(caplog.records) == 1 and "alex" not in caplog.text


def test_scrub_paths(me):
    assert privacy.scrub_paths(f"see {me}/docs/a.md and {me}") == "see ~/docs/a.md and ~"
    assert privacy.scrub_paths("/home/alex/x /Users/alex/y") == "~/x ~/y"
    assert privacy.scrub_paths("/home/alexa/x /opt/alex/y") == "/home/alexa/x /opt/alex/y"
    assert privacy.scrub_paths("") == "" and privacy.scrub_paths(None) == ""


def test_commit_never_uses_the_global_git_user(me, tmp_path):
    repo = tmp_path / "bare"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("x\n")
    commit_paths(repo, ["a.txt"], f"note {me}/a.txt")
    log = subprocess.run(["git", "-C", str(repo), "log", "--format=%an %ae %cn %ce %s"], capture_output=True,
                         text=True, check=True).stdout
    assert USER not in log and str(me) not in log and "moshpit" in log


def test_repo_files_and_git_log_carry_no_user_name_or_home_path(me, tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", USER)  # the old default: the OS user name
    local = me / "notes" / "brief.md"
    local.parent.mkdir()
    local.write_text("a brief\n")
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        assert client.app.state.actor == "po"
        f.ok(f.post("/discovery/sources", {"kind": "link", "ref": str(local), "note": f"from {me}/notes",
                                           "fetch": False}), 201)
        conn = db.connect(client.app.state.db_path)
        try:
            po.add(conn, {"id": "demo", "repo_path": str(repo)}, "Which format?", "CSV", by="human",
                   context=f"the file {me}/notes/brief.md")
            conn.commit()
        finally:
            conn.close()
    seen = []
    for p in repo.rglob("*"):
        if p.is_file() and ".git" not in p.relative_to(repo).parts:
            seen.append(p.read_text(errors="ignore"))
    text = "\n".join(seen)
    assert "added_by: po" in text and "~/notes/brief.md" in text
    log = subprocess.run(["git", "-C", str(repo), "log", "--all", "--format=%an|%ae|%cn|%ce|%s%n%b"],
                         capture_output=True, text=True, check=True).stdout
    # the fixture's own first commits are authored "t"; every moshpit commit is neutral
    for blob in (text, log):
        assert USER not in blob.lower() and str(me) not in blob
