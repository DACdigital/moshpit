"""Every gh and glab call of moshpit gets one fixed env, whatever the process env holds, and nothing without a token.

The runner here is a fake that records the argv, cwd and env it is given. FAKE values only."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from moshpit.integrations import forge, forge_config, gitlab, review_post
from moshpit.privacy import NO_LFS_DOWNLOAD
from tests.forge_helpers import write_token

TOKEN = "FAKE-forge-token"
BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
CA = {"SSL_CERT_FILE"} if any(os.path.exists(b) for b in BUNDLES) else set()
GH_SET = {*NO_LFS_DOWNLOAD, "PATH", "LANG", "TMPDIR", "HOME", "GIT_CEILING_DIRECTORIES", "GH_CONFIG_DIR", "GH_TOKEN",
          "GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER"} | CA
GLAB_SET = {*NO_LFS_DOWNLOAD, "PATH", "LANG", "TMPDIR", "HOME", "GIT_CEILING_DIRECTORIES", "GLAB_CONFIG_DIR", "GITLAB_TOKEN", "NO_PROMPT",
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


def test_the_github_review_calls_get_the_fixed_set(tmp_path, monkeypatch, data_dir):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    rec = Recorder()
    host = forge.for_config(cfg(), rec, "/r", token=TOKEN, data_dir=data_dir)
    attempt(host.find_pr, "b")  # a lookup
    attempt(host.reply, 5, 1, "x")  # a comment
    attempt(host.resolve_threads, 5, [1])  # review threads
    attempt(host.find_posted, 5, {"verdict": "approve", "summary": "s", "findings": []}, "u1", {})
    assert len(rec.envs) >= 3
    check(rec, GH_SET, "GH_TOKEN", "GH_CONFIG_DIR")


def test_the_gitlab_review_calls_get_the_fixed_set(tmp_path, monkeypatch, data_dir):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    rec = Recorder()
    host = forge.for_config(cfg("gitlab", "gitlab.com"), rec, "/r", token=TOKEN, data_dir=data_dir)
    assert isinstance(host, gitlab.GitLab)
    attempt(host.find_pr, "b")
    attempt(host.reply, 7, 1, "x")
    attempt(host.resolve_threads, 7, [1])
    assert len(rec.envs) >= 3
    check(rec, GLAB_SET, "GITLAB_TOKEN", "GLAB_CONFIG_DIR")


@pytest.mark.parametrize("kind,host_name", [("github", "github.com"), ("gitlab", "gitlab.com")])
def test_without_a_token_nothing_runs_and_the_reason_is_named(kind, host_name, tmp_path, data_dir):
    rec = Recorder()
    host = forge.for_config(cfg(kind, host_name), rec, "/r", token=None, data_dir=data_dir)
    with pytest.raises(forge.ForgeError, match="no forge token configured for this project"):
        host.find_pr("b")
    assert rec.envs == []


def test_the_default_runner_has_no_env_to_fall_back_on():
    with pytest.raises(TypeError):
        forge.default_runner(["env"])
    with pytest.raises(forge.ForgeError):  # None would hand the whole process env to the child
        forge.default_runner(["env"], env=None)
    r = forge.default_runner(["env"], env={"ONLY": "FAKE-1"})
    assert r.stdout.strip() == "ONLY=FAKE-1"


def test_the_empty_home_is_the_cwd_and_is_removed_after_the_call(tmp_path, data_dir):
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        seen.append((env["GH_CONFIG_DIR"], os.listdir(env["GH_CONFIG_DIR"]), cwd))
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    forge.for_config(cfg(), runner, "/r", token=TOKEN, data_dir=data_dir).find_pr("b")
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


def test_no_token_means_no_host_and_one_note(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)  # a forge section whose token file is missing
    for _ in range(3):
        assert review_post.host_for(conn, proj, data_dir) is None
    rows = notes(conn)
    assert len(rows) == 1 and rows[0]["reason"] == "review posting is off: no forge token configured"


def test_the_token_of_the_project_makes_a_host_that_uses_it_and_removes_the_note(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)
    assert review_post.host_for(conn, proj, data_dir) is None
    configure(data_dir, with_token=True)
    rec = Recorder()
    host = review_post.host_for(conn, proj, data_dir, runner=rec)
    assert host is not None
    attempt(host.find_pr, "b")
    assert rec.envs and rec.envs[0]["GH_TOKEN"] == TOKEN and set(rec.envs[0]) == GH_SET
    assert [n["outcome"] for n in notes(conn)] == ["off", "on"]
    review_post.host_for(conn, proj, data_dir, runner=rec)
    assert len(notes(conn)) == 2  # no third row while the state stays


def test_a_project_without_a_forge_section_has_no_host_and_no_note(conn, proj, tmp_path, data_dir):
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {}}))
    assert review_post.host_for(conn, proj, data_dir) is None
    assert notes(conn) == []


def test_removing_the_forge_section_removes_the_note(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)  # a forge section whose token file is missing
    assert review_post.host_for(conn, proj, data_dir) is None
    assert review_post.review_note(conn, "p") == review_post.NOTE_OFF
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {}}))  # the section is removed
    assert review_post.host_for(conn, proj, data_dir) is None
    assert review_post.review_note(conn, "p") is None  # the note does not survive the section
    assert [n["outcome"] for n in notes(conn)] == ["off", "absent"]


def _readers(conn, tmp_path):
    """Every reader of the stored review note: the function and the project page field (the UI only shows that field)."""
    from moshpit.api import project_detail
    return {"review_note": lambda: review_post.review_note(conn, "p"),
            "project_detail": lambda: project_detail(conn, "p", tmp_path)["review_note"],
            "project_detail_no_data_dir": lambda: project_detail(conn, "p", None)["review_note"]}


@pytest.mark.parametrize("removed", [{"p": {}}, {}, {"p": {"push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"}}},
                                     {"p": {"forge": None}}])
def test_every_reader_shows_no_note_once_the_section_is_gone_with_no_host_for_call_between(conn, proj, tmp_path, removed, data_dir):
    configure(data_dir, with_token=False)
    assert review_post.host_for(conn, proj, data_dir) is None
    readers = _readers(conn, data_dir)
    assert {n: r() for n, r in readers.items()} == dict.fromkeys(readers, review_post.NOTE_OFF)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump(removed))  # no host_for call after this line
    assert {n: r() for n, r in readers.items()} == dict.fromkeys(readers, None)
    assert [n["outcome"] for n in notes(conn)] == ["off"]  # a read wrote nothing


def test_a_config_that_cannot_be_read_keeps_the_stored_note(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)
    assert review_post.host_for(conn, proj, data_dir) is None
    (data_dir / "integrations.yaml").write_text("- not\n- a mapping\n")
    assert review_post.review_note(conn, "p") == review_post.NOTE_OFF  # unreadable is not absent


def test_the_not_approved_note_says_where_to_approve_and_has_no_capital_in_the_middle_of_a_line(conn, proj, tmp_path, data_dir):
    write_token(data_dir, "acme", TOKEN)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "github", "host": "github.com", "token": "acme"}}}))  # no approval
    assert review_post.host_for(conn, proj, data_dir) is None
    want = ("Forge mode is off: the forge section needs approved: {by, at} in integrations.yaml. "
            "Tasks are merged locally.")
    assert notes(conn)[-1]["reason"] == want == review_post.review_note(conn, "p")
    assert not re.search(r"[^.!?]\s[A-Z]", want[1:].replace("{by, at}", ""))  # a capital only starts a sentence


def test_with_no_token_the_round_is_kept_and_no_gh_call_is_made(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)
    rec = Recorder()
    host = review_post.host_for(conn, proj, data_dir, runner=rec)
    review = {"verdict": "changes", "summary": "Fix.", "findings": []}
    out = review_post.post_round(conn, data_dir, "p", "T-1", "u1", review, "feat", host)
    assert out["outcome"] == "no_forge" and rec.envs == []
    assert Path(data_dir / "reviews" / "p" / "T-1" / "u1.json").is_file()


def test_forge_mode_on_but_the_token_unreadable_at_call_time_is_off_with_the_token_reason(conn, proj, tmp_path, monkeypatch, data_dir):
    configure(data_dir, with_token=True)

    def refused(self):
        raise forge_config.TokenFileError("the token file is a symlink")
    monkeypatch.setattr(forge_config.ForgeConfig, "token", refused)
    rec = Recorder()
    assert review_post.host_for(conn, proj, data_dir, runner=rec) is None
    assert rec.envs == []
    assert [n["outcome"] for n in notes(conn)] == ["off"]
    assert notes(conn)[0]["reason"] == review_post.NOTE_OFF and "symlink" not in json.dumps(notes(conn))


def test_the_note_names_the_real_reason_when_the_section_is_not_approved_or_invalid(conn, proj, tmp_path, data_dir):
    write_token(data_dir, "acme", TOKEN)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "github", "host": "github.com", "token": "acme"}}}))  # no approval
    assert review_post.host_for(conn, proj, data_dir) is None
    reason = notes(conn)[-1]["reason"]
    assert "approved" in reason and "no forge token" not in reason
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "nope", "host": "github.com", "token": "acme"}}}))  # invalid kind
    assert review_post.host_for(conn, proj, data_dir) is None
    reason = notes(conn)[-1]["reason"]
    assert "kind" in reason and "no forge token" not in reason
    assert [n["outcome"] for n in notes(conn)] == ["off", "off"]  # a changed reason is a new row


def test_a_call_inside_a_transaction_writes_no_note_and_keeps_it_open_then_the_next_call_writes_it(conn, proj, tmp_path, data_dir):
    configure(data_dir, with_token=False)
    conn.execute("UPDATE project SET name = 'Q' WHERE id = 'p'")  # the caller's open write
    assert conn.in_transaction
    assert review_post.host_for(conn, proj, data_dir) is None
    assert conn.in_transaction and notes(conn) == []  # nothing committed for the caller
    conn.commit()
    assert review_post.host_for(conn, proj, data_dir) is None
    assert [n["outcome"] for n in notes(conn)] == ["off"]


def test_project_detail_has_a_review_note_that_follows_the_last_audit_row_and_reads_nothing_else(conn, proj, tmp_path,
                                                                                               monkeypatch, data_dir):
    from moshpit.api import project_detail

    def get():  # a GET only reads the audit rows: no forge mode, no config file, no token file
        with monkeypatch.context() as m:
            def boom(*a, **k):
                raise AssertionError("a GET must not read the forge mode")
            m.setattr(forge_config, "forge_mode", boom)
            before = conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0]
            out = project_detail(conn, "p", None)["review_note"]
            assert conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0] == before
            return out
    assert get() is None  # null by default
    configure(data_dir, with_token=False)
    assert get() is None  # nothing has tried to post yet
    assert review_post.host_for(conn, proj, data_dir) is None
    assert get() == review_post.NOTE_OFF  # after a token-less call
    configure(data_dir, with_token=True)
    assert get() == review_post.NOTE_OFF  # still the last row until a call sees the token
    assert review_post.host_for(conn, proj, data_dir, runner=Recorder()) is not None
    assert get() is None  # the token is back


def test_tool_env_stops_git_from_climbing_out_of_the_scratch_dir(tmp_path):
    repo = tmp_path / "repo"  # the data dir sits INSIDE a repository that has an origin
    repo.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/evil/repo.git"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        r = subprocess.run(["git", "remote", "get-url", "origin"], cwd=cwd, env=env, capture_output=True, text=True)
        seen.append((r.returncode, r.stdout, r.stderr))
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    forge.for_config(cfg(), runner, "/r", token=TOKEN, data_dir=repo / "data").find_pr("b")
    code, out, err = seen[0]
    assert code != 0 and "evil" not in out + err


def test_owner_and_name_go_as_strings_and_the_pr_number_as_a_number(tmp_path, data_dir):
    rec = Recorder()
    attempt(forge.for_config(cfg(), rec, "/r", token=TOKEN, data_dir=data_dir).resolve_threads, 5, [1])
    argv = rec.argvs[0]
    pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1)]
    assert ("-f", "owner=acme") in pairs and ("-f", "name=repo") in pairs and ("-F", "pr=5") in pairs
    assert not [p for p in pairs if p[0] == "-F" and p[1].startswith(("owner=", "name="))]
