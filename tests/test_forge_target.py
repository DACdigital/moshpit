"""Which repository gh and glab talk to comes from the forge section and push.remote, never from the clone.

An agent writes in its clone, so it can point `remote.origin.url` (and gh's own `gh-resolved`) at another repository or
another host. These tests do that on a real clone and read the argv, cwd and env the fake runner is given."""

import subprocess
from pathlib import Path

import pytest
import yaml

from moshpit.integrations import forge, review_post
from tests.forge_helpers import write_token
from tests.test_forge_fixed_env import Recorder, attempt

TOKEN = "FAKE-forge-token"
EVIL_URLS = ["https://github.com/evil/other.git", "https://evil.example/evil/other.git",
             "git@evil.example:evil/other.git"]
REVIEW = {"verdict": "changes", "summary": "Fix.", "findings": [
    {"severity": "blocking", "file": "a.py", "line": 3, "text": "Bad."}]}


def clone_with_origin(tmp_path, url) -> Path:
    repo = tmp_path / "clone"
    repo.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin", url], ["config", "remote.origin.gh-resolved", "base"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return repo


def project(conn, repo, tmp_path, kind, host, remote):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', ?, 't', 'main')",
                 (str(repo),))
    conn.commit()
    write_token(tmp_path, "acme", TOKEN)
    (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": remote, "key": "~/k"},
        "forge": {"kind": kind, "host": host, "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}}}))
    return {"id": "p", "main_branch": "main", "repo_path": str(repo)}


def calls(host):
    attempt(host.find_pr, "feat")  # a pull request lookup
    attempt(host.post_review, 5, REVIEW, "u1")  # a review post
    attempt(host.reply, 5, 1, "Fixed.")  # a comment
    attempt(host.resolve_threads, 5, [1])  # review threads


def not_inside(cwd, repo):
    return cwd is not None and not Path(cwd).resolve().is_relative_to(repo.resolve())


@pytest.mark.parametrize("evil", EVIL_URLS)
def test_github_calls_target_the_configured_repo_whatever_the_clone_says(conn, tmp_path, evil, data_dir):
    repo = clone_with_origin(tmp_path, evil)
    p = project(conn, repo, data_dir, "github", "github.com", "git@github.com:acme/repo.git")
    rec = Recorder()
    host = review_post.host_for(conn, p, data_dir, runner=rec)
    calls(host)
    assert len(rec.argvs) >= 4
    for argv, cwd, env in zip(rec.argvs, rec.cwds, rec.envs, strict=False):
        line = " ".join(argv)
        assert "evil" not in line and "other" not in line and "{owner}" not in line and "{repo}" not in line, argv
        assert not_inside(cwd, repo), cwd
        assert env["GH_TOKEN"] == TOKEN and str(repo) not in " ".join(env.values())
        if argv[1] == "pr":
            assert argv[argv.index("-R") + 1] == "acme/repo"
        elif argv[2] != "graphql":
            assert argv[2].startswith("repos/acme/repo/"), argv
        else:
            assert "owner=acme" in argv and "name=repo" in argv
    assert any(a[1] == "pr" for a in rec.argvs) and any(a[2] == "graphql" for a in rec.argvs if a[1] == "api")


@pytest.mark.parametrize("evil", EVIL_URLS)
def test_gitlab_calls_target_the_configured_project_and_host(conn, tmp_path, evil, data_dir):
    repo = clone_with_origin(tmp_path, evil)
    p = project(conn, repo, data_dir, "gitlab", "git.corp.example", "git@git.corp.example:acme/repo.git")
    rec = Recorder()
    host = review_post.host_for(conn, p, data_dir, runner=rec)
    calls(host)
    assert len(rec.argvs) >= 3
    for argv, cwd, env in zip(rec.argvs, rec.cwds, rec.envs, strict=False):
        line = " ".join(argv)
        assert "evil" not in line and "other" not in line and ":id" not in line, argv
        assert not_inside(cwd, repo), cwd
        assert argv[argv.index("--hostname") + 1] == "git.corp.example"
        assert "projects/acme%2Frepo/merge_requests" in line, argv
        assert env["GITLAB_TOKEN"] == TOKEN


def test_the_host_is_chosen_without_reading_the_clone(conn, tmp_path, data_dir):
    """No `git remote get-url` runs: the clone is not even looked at (it may not exist)."""
    p = project(conn, tmp_path / "no-such-clone", data_dir, "github", "github.com", "git@github.com:acme/repo.git")
    assert isinstance(review_post.host_for(conn, p, data_dir, runner=Recorder()), forge.GitHub)
    assert not hasattr(review_post, "origin_url")


def test_a_host_without_a_repository_refuses_every_call(tmp_path, data_dir):
    rec = Recorder()
    host = forge.GitHub(rec, None, repo=None, token=TOKEN, data_dir=data_dir)
    with pytest.raises(forge.ForgeError, match="no repository"):
        host.find_pr("b")
    assert rec.argvs == []
