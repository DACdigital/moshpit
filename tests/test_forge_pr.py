"""Find-or-create of a pull request (GitHub) and its flow-layer state. A fake runner stands in for `gh`: no network."""

import json
import subprocess

import pytest
import yaml

from moshpit import audit, db
from moshpit.flow import forge_flow
from moshpit.integrations import forge, forge_config
from moshpit.integrations.config import data_dir_of

TOKEN = "ghp_secretsecretsecret123456"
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
        if verb in self.fail and self.fail[verb][1] > 0:
            err, n = self.fail[verb]
            self.fail[verb] = (err, n - 1)
            return subprocess.CompletedProcess(argv, 1, "", err)
        if verb == "find":
            return subprocess.CompletedProcess(argv, 0, json.dumps([p for p in self.prs if p["state"] == "open"]), "")
        if verb == "create":
            body = json.loads(stdin)
            pr = {"number": len(self.prs) + 7, "html_url": f"https://github.com/acme/repo/pull/{len(self.prs) + 7}",
                  "state": "open", "draft": body.get("draft", False), "node_id": f"PR_{len(self.prs)}", "head": body["head"]}
            self.prs.append({**pr, "sent": body})
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        for p in self.prs:  # ready
            p["draft"] = False
        return subprocess.CompletedProcess(argv, 0, "{}", "")


@pytest.fixture
def env(tmp_path, conn, monkeypatch):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    monkeypatch.setenv("MOSHPIT_FORGE_ACME", TOKEN)
    monkeypatch.setenv("GH_TOKEN", "machine-global-login")
    (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "k"},
        "forge": {"kind": "github", "host": "github.com", "token_env": "MOSHPIT_FORGE_ACME",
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
    assert set(d) == {"task", "step", "outcome", "reason"} and d["task"] == "T-1" and d["step"] == "pr"
    text = json.dumps(rows) + json.dumps(r)
    assert TOKEN not in text and "/home/zed" not in text


def test_a_success_writes_an_ok_row(env):
    open_pr(env)
    d = env.rows()[0]["detail"]
    assert d["outcome"] == "ok" and d["step"] == "pr"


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
