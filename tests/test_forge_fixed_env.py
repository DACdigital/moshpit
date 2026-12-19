"""Every gh and glab call of moshpit gets one fixed env, whatever the process env holds, and nothing without a token.

The runner here is a fake that records the argv, cwd and env it is given. FAKE values only."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from moshpit.integrations import forge, forge_config, gitlab, review_post
from tests.forge_helpers import write_token

TOKEN = "FAKE-forge-token"
BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
CA = {"SSL_CERT_FILE"} if any(os.path.exists(b) for b in BUNDLES) else set()
GH_SET = {"PATH", "LANG", "TMPDIR", "HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GH_PROMPT_DISABLED",
          "GH_NO_UPDATE_NOTIFIER"} | CA
GLAB_SET = {"PATH", "LANG", "TMPDIR", "HOME", "GLAB_CONFIG_DIR", "GITLAB_TOKEN", "NO_PROMPT",
            "GLAB_CHECK_UPDATE"} | CA
PROXY = "http://FAKEUSER:FAKEPASS@proxy"
POISON = {"HTTPS_PROXY": PROXY, "https_proxy": PROXY, "HTTP_PROXY": PROXY, "ALL_PROXY": PROXY,
          "NO_PROXY": "FAKE-no-proxy", "no_proxy": "FAKE-no-proxy", "SSL_CERT_DIR": "/FAKE/certs",
          "PATH": "/FAKE/bin:/usr/bin", "LANG": "FAKE.lang", "TMPDIR": "/FAKE/tmp", "GH_HOST": "FAKE.example",
          "GITHUB_TOKEN": "FAKE-machine-gh", "GITLAB_TOKEN": "FAKE-machine-glab", "HOME": "/FAKE/home"}


class Recorder:
    def __init__(self):
        self.envs: list[dict] = []
        self.argvs: list[list[str]] = []
        self.cwds: list = []

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        self.argvs.append(list(argv))
        self.envs.append(env)
        self.cwds.append(cwd)
        return subprocess.CompletedProcess(argv, 0, "[]", "")


def attempt(fn, *a):
    try:
        fn(*a)
    except (forge.ForgeError, TypeError, KeyError):  # the fake answers "[]": only what it saw matters
        pass


def cfg(kind="github", host="github.com", data_dir=None):
    return forge_config.ForgeConfig(kind, host, "acme", "acme/repo", "Owner", "2026-12-18", data_dir)


def check(rec, expected, token_name, home_name):
    assert rec.envs
    for e in rec.envs:
        assert e is not None and set(e) == expected, (set(e) ^ expected) if e else e
        assert e[token_name] == TOKEN
        assert not any("FAKE" in v for k, v in e.items() if k != token_name), e
        assert not any("proxy" in k.lower() for k in e)
        assert e["PATH"] == "/usr/local/bin:/usr/bin:/bin" and e["LANG"] == "C.UTF-8"
        assert e["HOME"] == e[home_name] and e["HOME"] != "/FAKE/home"


def test_the_github_review_calls_get_the_fixed_set(tmp_path, monkeypatch):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    rec = Recorder()
    host = forge.for_config(cfg(), rec, "/r", token=TOKEN, data_dir=tmp_path)
    attempt(host.find_pr, "b")  # a lookup
    attempt(host.reply, 5, 1, "x")  # a comment
    attempt(host.resolve_threads, 5, [1])  # review threads
    attempt(host.find_posted, 5, {"verdict": "approve", "summary": "s", "findings": []}, "u1", {})
    assert len(rec.envs) >= 3
    check(rec, GH_SET, "GH_TOKEN", "GH_CONFIG_DIR")


def test_the_gitlab_review_calls_get_the_fixed_set(tmp_path, monkeypatch):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    rec = Recorder()
    host = forge.for_config(cfg("gitlab", "gitlab.com"), rec, "/r", token=TOKEN, data_dir=tmp_path)
    assert isinstance(host, gitlab.GitLab)
    attempt(host.find_pr, "b")
    attempt(host.reply, 7, 1, "x")
    attempt(host.resolve_threads, 7, [1])
    assert len(rec.envs) >= 3
    check(rec, GLAB_SET, "GITLAB_TOKEN", "GLAB_CONFIG_DIR")


@pytest.mark.parametrize("kind,host_name", [("github", "github.com"), ("gitlab", "gitlab.com")])
def test_without_a_token_nothing_runs_and_the_reason_is_named(kind, host_name, tmp_path):
    rec = Recorder()
    host = forge.for_config(cfg(kind, host_name), rec, "/r", token=None, data_dir=tmp_path)
    with pytest.raises(forge.ForgeError, match="no forge token configured for this project"):
        host.find_pr("b")
    assert rec.envs == []


def test_the_default_runner_has_no_env_to_fall_back_on():
    with pytest.raises(TypeError):
        forge.default_runner(["env"])
    r = forge.default_runner(["env"], env={"ONLY": "FAKE-1"})
    assert r.stdout.strip() == "ONLY=FAKE-1"


def test_the_empty_home_is_the_cwd_and_is_removed_after_the_call(tmp_path):
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        seen.append((env["GH_CONFIG_DIR"], os.listdir(env["GH_CONFIG_DIR"]), cwd))
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    forge.for_config(cfg(), runner, "/r", token=TOKEN, data_dir=tmp_path).find_pr("b")
    home, listing, cwd = seen[0]
    assert listing == [] and not os.path.exists(home) and cwd == home


# the project's token and the one note ----------------------------------------------------------------------------

@pytest.fixture
def proj(conn, tmp_path):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    conn.commit()
    return {"id": "p", "main_branch": "main", "repo_path": "/r"}


def configure(tmp_path, with_token: bool):
    if with_token:
        write_token(tmp_path, "acme", TOKEN)
    (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "github", "host": "github.com", "token": "acme",
                  "approved": {"by": "Owner", "at": "2026-12-18"}}}}))


def notes(conn):
    return [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM audit_event WHERE project_id = 'p' AND action = ? ORDER BY id", (review_post.NOTE_ACTION,))]


def test_no_token_means_no_host_and_one_note(conn, proj, tmp_path):
    configure(tmp_path, with_token=False)  # a forge section whose token file is missing
    for _ in range(3):
        assert review_post.host_for(conn, proj, tmp_path) is None
    rows = notes(conn)
    assert len(rows) == 1 and rows[0]["reason"] == "review posting is off: no forge token configured"


def test_the_token_of_the_project_makes_a_host_that_uses_it_and_removes_the_note(conn, proj, tmp_path):
    configure(tmp_path, with_token=False)
    assert review_post.host_for(conn, proj, tmp_path) is None
    configure(tmp_path, with_token=True)
    rec = Recorder()
    host = review_post.host_for(conn, proj, tmp_path, runner=rec)
    assert host is not None
    attempt(host.find_pr, "b")
    assert rec.envs and rec.envs[0]["GH_TOKEN"] == TOKEN and set(rec.envs[0]) == GH_SET
    assert [n["outcome"] for n in notes(conn)] == ["off", "on"]
    review_post.host_for(conn, proj, tmp_path, runner=rec)
    assert len(notes(conn)) == 2  # no third row while the state stays


def test_a_project_without_a_forge_section_has_no_host_and_no_note(conn, proj, tmp_path):
    (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({"p": {}}))
    assert review_post.host_for(conn, proj, tmp_path) is None
    assert notes(conn) == []


def test_with_no_token_the_round_is_kept_and_no_gh_call_is_made(conn, proj, tmp_path):
    configure(tmp_path, with_token=False)
    rec = Recorder()
    host = review_post.host_for(conn, proj, tmp_path, runner=rec)
    review = {"verdict": "changes", "summary": "Fix.", "findings": []}
    out = review_post.post_round(conn, tmp_path, "p", "T-1", "u1", review, "feat", host)
    assert out["outcome"] == "no_forge" and rec.envs == []
    assert Path(tmp_path / "reviews" / "p" / "T-1" / "u1.json").is_file()
