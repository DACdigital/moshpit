"""Find-or-create of a pull request (GitHub) and its flow-layer state. A fake runner stands in for `gh`: no network."""

import json
import os
import sqlite3
from pathlib import Path
import subprocess

import pytest
import yaml

from moshpit import audit, db
from moshpit.flow import forge_flow
from moshpit.integrations import forge, forge_config
from moshpit.integrations.config import data_dir_of
from moshpit.privacy import NO_LFS_DOWNLOAD
from tests.forge_helpers import write_token

TOKEN = "FAKE-forge-token"
OK = object()


class FakeGh:
    """A stateful gh: it keeps the pull requests it was asked to create. `fail`: a (stderr, times) for one verb."""

    def __init__(self):
        self.prs: list[dict] = []
        self.calls: list[tuple[list[str], str | None, dict | None]] = []
        self.fail: dict[str, tuple[str, int]] = {}
        self.timeout = False

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        self.calls.append((list(argv), stdin, env))
        if self.timeout:
            raise subprocess.TimeoutExpired(argv, 60)
        line = " ".join(argv)
        verb = "create" if "--method POST" in line else "ready" if "ready" in line else "find"
        if "--method PATCH" in line or line.split("?")[0].rsplit("/", 1)[-1].isdigit():  # one pull request: its text
            verb = "text"
        if verb in self.fail and self.fail[verb][1] > 0:
            err, n = self.fail[verb]
            self.fail[verb] = (err, n - 1)
            return subprocess.CompletedProcess(argv, 1, "", err)
        if verb == "find":
            return subprocess.CompletedProcess(argv, 0, json.dumps([p for p in self.prs if p["state"] == "open"]), "")
        if verb == "text":
            pr = next(p for p in self.prs if f"/pulls/{p['number']}" in line)
            if stdin:
                pr["sent"]["body"] = json.loads(stdin)["body"]
            return subprocess.CompletedProcess(argv, 0, json.dumps({**pr, "body": pr["sent"]["body"]}), "")
        if verb == "create":
            body = json.loads(stdin)
            pr = {"number": len(self.prs) + 7, "html_url": f"https://github.com/acme/repo/pull/{len(self.prs) + 7}",
                  "state": "open", "draft": body.get("draft", False), "node_id": f"PR_{len(self.prs)}", "head": body["head"]}
            self.prs.append({**pr, "sent": body})
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        for p in self.prs:  # ready
            if str(p["number"]) == argv[3] and p["state"] != "open":  # as gh 2.102 says it, also for a merged one
                return subprocess.CompletedProcess(argv, 1, "", f"X Pull request acme/repo#{p['number']} is closed. Only draft "
                                                   'pull requests can be marked as "ready for review"')
            p["draft"] = "--undo" in argv
        return subprocess.CompletedProcess(argv, 0, "{}", "")


@pytest.fixture
def env(tmp_path, conn, monkeypatch, data_dir):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    write_token(data_dir, "acme", TOKEN)
    monkeypatch.setenv("GH_TOKEN", "machine-global-login")
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "github", "host": "github.com", "token": "acme",
                  "approved": {"by": "Owner", "at": "2026-12-18"}}}}))
    conn.commit()

    class E:
        pass
    e = E()
    e.conn, e.gh = conn, FakeGh()
    e.project = {"id": "p", "main_branch": "main", "repo_path": "/r"}
    e.task = {"id": "T-1", "title": "Add login", "description": "Users can sign in.", "branch": "task/T-1"}
    e.cfg = forge_config.forge_mode(conn, e.project).config
    e.rows = lambda: [x for x in audit.list_events(conn, "p")[0] if x["action"] == "forge pr"]
    return e


def open_pr(e, **kw):
    return forge.open_pr(e.conn, e.project, e.task, e.cfg, runner=e.gh, **kw)


def test_create_when_none_exists_and_uses_the_project_token_only(env):
    r = open_pr(env)
    assert r == {"ok": True, "number": 7, "url": "https://github.com/acme/repo/pull/7", "created": True}
    for argv, _stdin, e in env.gh.calls:
        assert e["GH_TOKEN"] == TOKEN  # the project's token, not the machine's login
        assert "acme/repo" in " ".join(argv)
    assert not any(TOKEN in " ".join(argv) for argv, _, _ in env.gh.calls)


def test_the_title_and_body_follow_the_spec(env):
    open_pr(env, criteria=["Login works", "Bad password is refused"])
    sent = env.gh.prs[0]["sent"]
    assert sent["title"] == "T-1: Add login"
    assert sent["head"] == "task/T-1" and sent["base"] == "main"
    assert "Users can sign in." in sent["body"] and "Bad password is refused" in sent["body"]


def test_the_body_is_scrubbed_of_home_paths_and_attribution(env):
    env.task["description"] = "See /home/zed/work/x.py\nGenerated with Claude Code"
    open_pr(env, criteria=["Co-Authored-By: Claude <a@b.c>", "real"])
    body = env.gh.prs[0]["sent"]["body"]
    assert "/home/zed" not in body and "Claude" not in body and "real" in body


def test_a_path_in_the_title_is_hidden_as_in_the_body(env):
    env.task["title"] = env.task["description"] = "Read /srv/client/x.py"
    open_pr(env)
    assert (env.gh.prs[0]["sent"]["title"], env.gh.prs[0]["sent"]["body"]) == ("T-1: Read <path>", "Read <path>")


def test_the_pull_request_is_a_draft_by_default_and_can_be_ready(env):
    open_pr(env)
    assert env.gh.prs[0]["sent"]["draft"] is True


def test_called_twice_creates_one_pull_request(env):
    a, b = open_pr(env), open_pr(env)
    assert len(env.gh.prs) == 1
    assert a["created"] is True and b["created"] is False and a["number"] == b["number"]


def test_an_existing_open_pull_request_is_reused_whatever_its_draft_state(env):
    env.gh.prs.append({"number": 3, "html_url": "https://github.com/acme/repo/pull/3", "state": "open",
                       "draft": False, "node_id": "X", "head": "task/T-1"})
    r = open_pr(env)
    assert r["number"] == 3 and r["created"] is False
    assert not any("--method POST" in " ".join(a) for a, _, _ in env.gh.calls)


def test_a_422_because_one_exists_now_finds_it(env):
    env.gh.fail["create"] = ("gh: A pull request already exists (HTTP 422)", 1)
    calls = {"n": 0}
    real = env.gh.__call__

    def runner(argv, stdin=None, cwd=None, env=None):
        if "--method" not in argv:
            calls["n"] += 1
            if calls["n"] == 2:  # the second lookup sees the one a racer made
                env_ = {"number": 9, "html_url": "https://github.com/acme/repo/pull/9", "state": "open", "draft": True,
                        "node_id": "N", "head": "task/T-1"}
                return subprocess.CompletedProcess(argv, 0, json.dumps([env_]), "")
        return real(argv, stdin, cwd, env)
    r = forge.open_pr(env.conn, env.project, env.task, env.cfg, runner=runner)
    assert r["ok"] and r["number"] == 9 and r["created"] is False


def test_forge_down_is_unreachable_and_never_raises(env):
    env.gh.timeout = True
    r = open_pr(env)
    assert r["ok"] is False and r["kind"] == "unreachable"
    assert env.rows()[0]["detail"]["outcome"] == "failed"


def test_a_refusal_is_refused(env):
    env.gh.fail["create"] = ("gh: Resource not accessible by personal access token (HTTP 403)", 1)
    r = open_pr(env)
    assert r["ok"] is False and r["kind"] == "refused"
    assert env.rows()[0]["detail"]["outcome"] == "refused"


def test_a_server_error_is_unreachable(env):
    env.gh.fail["find"] = ("gh: Bad gateway (HTTP 502)", 1)
    assert open_pr(env)["kind"] == "unreachable"


def test_audit_rows_have_the_detail_shape_and_no_token_or_path(env):
    env.gh.fail["create"] = (f"gh: bad credentials {TOKEN} at /home/zed/.config/gh/hosts.yml (HTTP 401)", 1)
    r = open_pr(env)
    rows = env.rows()
    assert len(rows) == 1
    d = rows[0]["detail"]
    assert set(d) == {"task", "step", "outcome", "reason"} and d["task"] == "T-1" and d["step"] == "create"
    text = json.dumps(rows) + json.dumps(r)
    assert TOKEN not in text and "/home/zed" not in text


def test_a_success_writes_an_ok_row(env):
    open_pr(env)
    d = env.rows()[0]["detail"]
    assert d["outcome"] == "ok" and d["step"] == "create"


def test_mark_ready_flips_the_draft_with_the_project_token(env):
    r = open_pr(env)
    out = forge.mark_ready(env.conn, env.project, env.task, env.cfg, r["number"], runner=env.gh)
    assert out["ok"] is True and env.gh.prs[0]["draft"] is False
    assert env.gh.calls[-1][2]["GH_TOKEN"] == TOKEN
    d = env.rows()[0]["detail"]
    assert d["step"] == "ready" and d["outcome"] == "ok"


def test_mark_ready_failure_is_structured_and_audited(env):
    env.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)
    out = forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=env.gh)
    assert out["ok"] is False and out["kind"] == "unreachable"
    assert env.rows()[0]["detail"]["outcome"] == "failed"


# flow layer ---------------------------------------------------------------------------------------------------

@pytest.fixture
def row(env):
    cols = {r["name"] for r in env.conn.execute("PRAGMA table_info(task)")}
    assert {"pr_number", "pr_url", "forge_state", "forge_error", "forge_claimed_at"} <= cols
    env.conn.execute("PRAGMA foreign_keys = OFF")
    env.conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, description, status, branch, created_by,"
                     " created_at) VALUES ('p', 'T-1', 'tu', 'PH', 'Add login', 'Users can sign in.', 'building',"
                     " 'task/T-1', 'm', 't')")
    env.conn.commit()
    return lambda: dict(env.conn.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone())


def test_flow_stores_the_pull_request_on_the_task(env, row):
    out = forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    t = row()
    assert out["ok"] and (t["pr_number"], t["forge_state"], t["forge_error"]) == (7, "pr_open", None)
    assert t["pr_url"] == "https://github.com/acme/repo/pull/7"


def test_flow_twice_keeps_one_pull_request(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    assert len(env.gh.prs) == 1 and row()["pr_number"] == 7


def test_flow_error_sets_pr_failed_and_keeps_the_state(env, row):
    env.gh.timeout = True
    out = forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    t = row()
    assert out["ok"] is False and t["forge_error"] == "pr_failed" and t["pr_number"] is None
    text = json.dumps(env.rows()) + json.dumps(out)
    assert TOKEN not in text and "/home" not in text


def test_a_later_success_clears_pr_failed(env, row):
    env.gh.timeout = True
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.gh.timeout = False
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    t = row()
    assert t["forge_error"] is None and t["forge_state"] == "pr_open"


def test_flow_holds_no_db_lock_during_the_network_call(env, row):
    other = db.connect(env.conn.execute("PRAGMA database_list").fetchone()[2])
    other.execute("PRAGMA busy_timeout = 0")
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        seen.append(e.conn.in_transaction)
        other.execute("BEGIN IMMEDIATE")  # raises at once if the flow held the write lock
        other.rollback()
        return e.gh(argv, stdin, cwd, env)
    e = env
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=runner)
    assert seen and not any(seen)
    other.close()


def test_flow_does_nothing_when_forge_mode_is_off(env, row):
    (data_dir_of(env.conn) / "integrations.yaml").write_text("p: {}")
    out = forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] is False and out["kind"] == "off" and env.gh.calls == []
    assert row()["forge_state"] is None


def test_flow_mark_ready(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    out = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    t = row()
    assert out["ok"] and env.gh.prs[0]["draft"] is False and t["forge_state"] == "pr_ready" and t["forge_error"] is None


def test_flow_ready_for_review_needs_no_merge_gate(env, row):
    """The pull request leaves draft when the task is handed over for review; no merge gate is needed at all."""
    env.conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'p'")  # a project that opens pull requests
    env.conn.commit()
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.conn.execute("UPDATE task SET status = 'review' WHERE id = 'T-1'")
    env.conn.commit()
    out = forge_flow.ready_for_review(env.conn, env.project, "T-1", runner=env.gh)
    t = row()
    assert out is not None and out["ok"] and env.gh.prs[0]["draft"] is False
    assert t["forge_state"] == "pr_ready" and t["forge_error"] is None


def test_flow_ready_for_review_of_a_task_back_at_the_builder_is_no(env, row):
    """A ready pull request stays ready when the task goes back to its builder; the ready step does nothing then."""
    env.conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'p'")  # a project that opens pull requests
    env.conn.commit()
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.conn.execute("UPDATE task SET status = 'review'")
    env.conn.commit()
    assert forge_flow.ready_for_review(env.conn, env.project, "T-1", runner=env.gh) is not None  # ready at review start
    env.conn.execute("UPDATE task SET status = 'building'")  # a send-back: the builder works on the findings
    env.conn.commit()
    assert forge_flow.ready_for_review(env.conn, env.project, "T-1", runner=env.gh) is None  # no-op while building
    assert row()["forge_state"] == "pr_ready" and env.gh.prs[0]["draft"] is False  # still ready, never back to draft


def test_flow_mark_ready_failure_sets_pr_failed_and_keeps_pr_open(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)
    out = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    t = row()
    assert out["ok"] is False and t["forge_state"] == "pr_open" and t["forge_error"] == "pr_failed"


def test_ensure_pr_does_not_move_a_ready_task_back_to_pr_open(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    assert row()["forge_state"] == "pr_ready"


def test_mark_ready_without_a_pull_request_is_a_structured_no(env, row):
    out = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] is False and out["kind"] == "no_pr" and env.gh.calls == []


# round 2 ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_token_is_refused_and_gh_is_never_called(env, tmp_path, value, data_dir):
    write_token(data_dir, "acme", value)  # the file went empty after the config was read
    r = open_pr(env)
    assert r["ok"] is False and r["kind"] == "refused"
    assert env.gh.calls == []
    out = forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=env.gh)
    assert out["kind"] == "refused" and env.gh.calls == []
    assert env.rows()[0]["detail"]["outcome"] == "refused"


def test_token_raises_on_an_empty_file_and_on_a_missing_one(env, tmp_path, data_dir):
    write_token(data_dir, "acme", " \n")
    with pytest.raises(ValueError):
        env.cfg.token()
    (data_dir / "forge" / "acme.token").unlink()
    with pytest.raises(ValueError):
        env.cfg.token()


BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
FIXED_GH_ENV = {*NO_LFS_DOWNLOAD, "PATH", "LANG", "TMPDIR", "HOME", "GIT_CEILING_DIRECTORIES", "GH_CONFIG_DIR", "GH_TOKEN",
                "GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER"} | ({"SSL_CERT_FILE"} if any(os.path.exists(b) for b in BUNDLES) else set())
ALLOWED_GH_ENV = FIXED_GH_ENV


def test_every_gh_call_gets_only_allow_listed_variables(env, monkeypatch):
    for k, v in {"GH_HOST": "evil.example", "GITHUB_TOKEN": "FAKE-gh-1", "GH_ENTERPRISE_TOKEN": "FAKE-gh-2",
                 "GH_DEBUG": "api", "GITHUB_ENTERPRISE_TOKEN": "FAKE-gh-3", "GH_REPO": "x/y",
                 "MOSHPIT_FORGE_OTHER": "FAKE-other-project-token", "ANTHROPIC_API_KEY": "FAKE-key",
                 "SSH_AUTH_SOCK": "/s"}.items():
        monkeypatch.setenv(k, v)
    open_pr(env)
    forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=env.gh)
    assert env.gh.calls
    for _argv, _stdin, e in env.gh.calls:
        assert set(e) <= ALLOWED_GH_ENV, set(e) - ALLOWED_GH_ENV
        assert e["GH_TOKEN"] == TOKEN
        assert not any("FAKE" in v and v != TOKEN for v in e.values())


def test_gh_gets_a_fixed_env_whatever_the_process_env_holds(env, monkeypatch, tmp_path):
    fakes = {"HTTPS_PROXY": "http://FAKEUSER:FAKEPASS@proxy", "https_proxy": "http://FAKEUSER:FAKEPASS@proxy",
             "HTTP_PROXY": "http://FAKEUSER:FAKEPASS@proxy", "ALL_PROXY": "socks5://FAKEUSER:FAKEPASS@proxy",
             "NO_PROXY": "FAKE-no-proxy", "no_proxy": "FAKE-no-proxy", "SSL_CERT_FILE": "/FAKE/bundle.pem",
             "SSL_CERT_DIR": "/FAKE/certs", "PATH": "/FAKE/bin:/usr/bin", "LANG": "FAKE.lang", "LC_ALL": "FAKE.lc",
             "TMPDIR": "/FAKE/tmp"}
    for k, v in fakes.items():
        monkeypatch.setenv(k, v)
    before = dict(os.environ)
    open_pr(env)
    assert env.gh.calls
    for _argv, _stdin, e in env.gh.calls:
        assert set(e) == FIXED_GH_ENV, set(e) ^ FIXED_GH_ENV
        assert not any("FAKE" in v for k, v in e.items() if k != "GH_TOKEN"), e
        assert e["PATH"] == "/usr/local/bin:/usr/bin:/bin" and e["LANG"] == "C.UTF-8"
        assert not any("proxy" in k.lower() for k in e)
        assert Path(e["TMPDIR"]).is_relative_to(tmp_path)  # a moshpit-owned dir of the data dir
    assert dict(os.environ) == before


def test_the_gh_tmp_dir_is_private_and_a_foreign_one_is_refused(env, tmp_path, monkeypatch):
    open_pr(env)
    tmp = Path(env.gh.calls[0][2]["TMPDIR"])
    assert tmp.stat().st_mode & 0o777 == 0o700 and tmp.stat().st_uid == os.getuid()
    tmp.chmod(0o755)
    with pytest.raises(forge.ForgeError, match="mode"):
        forge.GitHubPulls("acme/repo", TOKEN, env.gh, data_dir_of(env.conn)).find("task/T-1")


def test_a_ready_that_fails_then_succeeds_clears_pr_failed(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.gh.fail["ready"] = ("HTTP 502", 1)
    bad = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    assert bad["ok"] is False and row()["forge_error"] == "pr_failed" and row()["forge_state"] == "pr_open"
    good = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    assert good["ok"] is True
    assert row()["forge_state"] == "pr_ready" and row()["forge_error"] is None


def test_the_title_is_capped_at_256_characters(env):
    env.task["title"] = "x" * 400
    open_pr(env)
    assert len(env.gh.prs[0]["sent"]["title"]) <= 256


def test_the_body_is_capped_below_65536_characters(env):
    env.task["description"] = "y" * 100_000
    open_pr(env, criteria=["z" * 70_000])
    assert len(env.gh.prs[0]["sent"]["body"]) < 65_536


@pytest.mark.parametrize("text", ["Fixes #12", "fixes #12", "CLOSES #3", "Resolved #4", "resolves: #5", "fix #6",
                                  "closed #7", "Fixed https://github.com/other/repo/issues/9",
                                  "Closes acme/repo#8", "resolve  #1"])
def test_closing_keywords_in_agent_text_are_neutralised(env, text):
    env.task["description"] = f"Intro. {text}. Done."
    open_pr(env, criteria=[text])
    sent = env.gh.prs[0]["sent"]
    assert not forge.CLOSING_KEYWORD.search(sent["body"]), sent["body"]
    assert "Intro." in sent["body"] and "Done." in sent["body"]


def test_closing_keywords_in_the_title_are_neutralised(env):
    env.task["title"] = "Fixes #99"
    open_pr(env)
    assert not forge.CLOSING_KEYWORD.search(env.gh.prs[0]["sent"]["title"])


def test_mentions_in_agent_text_are_neutralised(env):
    env.task["description"] = "ping @octocat and @acme/team, mail a@b.c"
    open_pr(env, criteria=["@everyone look"])
    body = env.gh.prs[0]["sent"]["body"]
    import re
    assert not re.search(r"(?<![\w`])@\w", body), body
    assert "octocat" in body and "a@b.c" in body.replace("\u200d", "")


def test_a_plain_issue_reference_without_a_keyword_is_kept(env):
    env.task["description"] = "See #12 for context."
    open_pr(env)
    assert "See #12 for context." in env.gh.prs[0]["sent"]["body"]


def test_gh_has_no_login_of_the_machine_to_fall_back_on(env, tmp_path):
    import os

    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        d = env["GH_CONFIG_DIR"]
        seen.append((os.path.isdir(d), os.listdir(d), env.get("HOME"), d))
        return subprocess.CompletedProcess(argv, 0, "[]" if "pulls?head" in " ".join(argv) else "{}", "")
    forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=runner)
    isdir, listing, home, d = seen[0]
    assert isdir and listing == []
    assert home == d and home != os.environ.get("HOME")  # no HOME-based fallback
    assert not os.path.exists(d)  # removed after the call


def test_a_task_in_the_middle_of_a_merge_is_not_moved_by_mark_ready(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    env.conn.execute("UPDATE task SET forge_state = 'merging' WHERE id = 'T-1'")
    env.conn.commit()
    out = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] is False
    assert row()["forge_state"] == "merging" and row()["forge_error"] is None


def test_a_concurrent_move_between_the_call_and_the_write_is_kept(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)

    def runner(argv, stdin=None, cwd=None, env=None):
        e.conn.execute("UPDATE task SET forge_state = 'merging' WHERE id = 'T-1'")  # another writer, mid-call
        e.conn.commit()
        return e.gh(argv, stdin, cwd, env)
    e = env
    forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=runner)
    assert row()["forge_state"] == "merging"


@pytest.mark.parametrize("call", ["open", "ready"])
def test_the_adapter_refuses_inside_a_transaction_and_leaves_it_open(env, call):
    env.conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, description, status, branch, created_by,"
                     " created_at) VALUES ('p', 'T-1', 'tu', 'PH', 'Add login', 'x', 'building', 'task/T-1', 'm', 't')")
    assert env.conn.in_transaction  # the caller's open write
    if call == "open":
        out = forge.open_pr(env.conn, env.project, env.task, env.cfg, runner=env.gh)
    else:
        out = forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=env.gh)
    assert out["ok"] is False and out["kind"] == "in_transaction"
    assert env.gh.calls == [] and env.rows() == []
    assert env.conn.in_transaction  # not committed for the caller
    env.conn.rollback()
    assert env.conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0


def test_a_failed_ensure_pr_does_not_mark_a_merging_task(env, row):
    env.conn.execute("UPDATE task SET forge_state = 'merging' WHERE id = 'T-1'")
    env.conn.commit()
    env.gh.timeout = True
    out = forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] is False
    assert row()["forge_state"] == "merging" and row()["forge_error"] is None


def test_a_failure_after_a_concurrent_move_to_merging_leaves_forge_error_empty(env, row):
    forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)

    def runner(argv, stdin=None, cwd=None, env=None):
        e.conn.execute("UPDATE task SET forge_state = 'merging' WHERE id = 'T-1'")  # another writer, mid-call
        e.conn.commit()
        return subprocess.CompletedProcess(argv, 1, "", "boom")
    e = env
    out = forge_flow.mark_pr_ready(env.conn, env.project, row(), runner=runner)
    assert out["ok"] is False
    assert row()["forge_state"] == "merging" and row()["forge_error"] is None


def test_a_successful_ensure_pr_keeps_a_push_failed_error(env, row):
    env.conn.execute("UPDATE task SET forge_error = 'push_failed' WHERE id = 'T-1'")
    env.conn.commit()
    out = forge_flow.ensure_pr(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] and row()["forge_state"] == "pr_open" and row()["forge_error"] == "push_failed"


@pytest.mark.parametrize("call", ["ensure", "ready"])
def test_the_flow_refuses_inside_a_transaction_and_leaves_it_open(env, row, call):
    env.conn.execute("UPDATE task SET title = 'x' WHERE id = 'T-1'")  # the caller's open write
    assert env.conn.in_transaction
    fn = forge_flow.ensure_pr if call == "ensure" else forge_flow.mark_pr_ready
    out = fn(env.conn, env.project, row(), runner=env.gh)
    assert out["ok"] is False and out["kind"] == "in_transaction" and env.gh.calls == []
    assert env.conn.in_transaction  # not committed for the caller
    env.conn.rollback()
    assert row()["title"] == "Add login"


def test_note_state_refuses_inside_a_transaction(env, tmp_path, data_dir):
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"}, "forge": {"kind": "bitbucket"}}}))
    env.conn.execute("UPDATE project SET name = 'Q' WHERE id = 'p'")
    assert forge_config.note_state(env.conn, env.project, forge_config.forge_mode(env.conn, env.project)) is False
    assert env.conn.in_transaction
    env.conn.rollback()


def test_the_closed_sets_are_constants_and_checked_on_write(env, row):
    assert forge_flow.FORGE_STATES == ("pending", "pushed", "pr_open", "pr_ready", "merging", "merged_on_forge",
                                       "synced")
    assert forge_flow.FORGE_ERRORS == ("push_failed", "pr_failed", "merge_refused", "merge_failed", "sync_failed",
                                       "not_approved")
    with pytest.raises(ValueError):
        forge_flow._write(env.conn, env.project, row(), {"forge_state": "bogus"}, (None,))
    with pytest.raises(ValueError):
        forge_flow._write(env.conn, env.project, row(), {"forge_error": "bogus"}, (None,))
    assert row()["forge_state"] is None


def test_the_audit_steps_are_create_and_ready(env):
    r = open_pr(env)
    forge.mark_ready(env.conn, env.project, env.task, env.cfg, r["number"], runner=env.gh)
    steps = [x["detail"]["step"] for x in env.rows()]
    assert sorted(steps) == ["create", "ready"]
    env.gh.fail["find"] = ("gh: Bad gateway (HTTP 502)", 1)
    env.task["branch"] = "task/other"
    open_pr(env)
    assert env.rows()[0]["detail"]["step"] == "create"


def test_guarded_never_raises_when_the_audit_write_fails(env, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(forge, "_audit_pr", boom)
    assert open_pr(env)["ok"] is True  # success path: audit fails, result stands
    env.gh.timeout = True
    r = open_pr(env)  # failure path: audit fails again, still a result
    assert r["ok"] is False and r["kind"] == "unreachable"
    r = forge.mark_ready(env.conn, env.project, env.task, env.cfg, 7, runner=env.gh)
    assert r["ok"] is False


def test_the_body_has_no_absolute_path_at_all(env):
    env.task["description"] = "Run /opt/app/bin/run and see /var/log/x.log; keep a/b and https://x.io/y/z"
    open_pr(env, criteria=["edit /srv/data/f.txt"])
    body = env.gh.prs[0]["sent"]["body"]
    for p in ("/opt/app", "/var/log", "/srv/data"):
        assert p not in body
    assert "a/b" in body and "https://x.io/y/z" in body
