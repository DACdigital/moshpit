"""A merged task branch is deleted locally, and on the remote when the push succeeded."""

import subprocess

import pytest
import yaml

from moshpit.flow import merge, po
from moshpit.integrations import push
from tests.conftest import fake_push_files, run_git
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixtures and helper)
from tests.test_flow import flow  # noqa: F401
from tests.test_push import env  # noqa: F401


def branches(repo):
    return run_git(repo, "branch", "--list", "task/*").split()


def merged_flow(f, tmp_path, *, push_on, project_yaml=None, decisions=None, wrong_remote=False):
    """Run one task to review, set up the remote and settings, merge it. Returns (task id, merge response)."""
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    run_git(f.repo, "remote", "add", "origin", str(bare))
    branch = f.task(tid)["branch"]
    run_git(f.repo, "push", "-q", "origin", branch)  # the task branch exists on the remote
    if push_on:
        key = fake_push_files(tmp_path, tmp_path, "demo")
        (tmp_path / "integrations.yaml").write_text(yaml.safe_dump(
            {"demo": {"push": {"remote": str(tmp_path / "wrong.git") if wrong_remote else str(bare), "key": key, "branches": ["main"]}}}))
    if decisions:
        (f.repo / ".moshpit" / "decisions.md").write_text(decisions)
    if project_yaml:
        p = f.repo / ".moshpit" / "project.yaml"
        data = yaml.safe_load(p.read_text())
        data["branches"] = project_yaml
        p.write_text(yaml.safe_dump(data))
        run_git(f.repo, "add", ".moshpit")
        run_git(f.repo, "commit", "-q", "-m", "settings")
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    d = f.ok(f.decide(res["approval"]["id"]))
    return tid, branch, bare, d["effects"]["merge"]


def audit_actions(f):
    return [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]


def test_local_and_remote_branch_deleted_when_push_is_on(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True)
    assert m["outcome"] == "merged"
    assert branch not in run_git(f.repo, "branch", "--list").split()
    assert run_git(bare, "branch", "--list", "task/*") == ""
    assert m["branches"] == {"local": "deleted", "remote": "deleted"}
    assert {"branch deleted", "remote branch deleted"} <= set(audit_actions(f))


def test_remote_branch_kept_when_push_is_off(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=False)
    assert m["branches"] == {"local": "deleted"}
    assert branch not in run_git(f.repo, "branch", "--list").split()
    assert branch in run_git(bare, "branch", "--list", "task/*")


def test_remote_branch_kept_when_the_push_failed(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True, wrong_remote=True)
    assert m["outcome"] == "merged" and m["branches"] == {"local": "deleted"}
    assert branch in run_git(bare, "branch", "--list", "task/*")


def test_unmerged_branch_is_never_force_deleted(build_flow, tmp_path):
    f = build_flow
    f.script.on["reviewer"] = None
    run_git(f.repo, "checkout", "-q", "-b", "task/x")
    (f.repo / "x.txt").write_text("x")
    run_git(f.repo, "add", ".")
    run_git(f.repo, "commit", "-q", "-m", "unmerged work")
    run_git(f.repo, "checkout", "-q", "main")
    project = {"id": "demo", "repo_path": str(f.repo), "main_branch": "main"}
    with f.c.app.state.flow.conn() as c:
        out = merge._delete_branches(c, None, project, {"branch": "task/x"}, keep=False, actor_type="human", actor_id="m")
        assert out["local"] == "failed"
        assert "branch delete failed" in [e["action"] for e in __import__("moshpit.audit", fromlist=["x"]).list_events(c, "demo")[0]]
    assert "task/x" in run_git(f.repo, "branch", "--list").split()


def test_remote_delete_failure_does_not_fail_the_merge(build_flow, tmp_path, monkeypatch, data_dir):
    f = build_flow
    real = push._git

    def flaky(repo, *args, env=None, **kw):
        if "--delete" in args:
            raise subprocess.TimeoutExpired("git", 1)
        return real(repo, *args, env=env, **kw)

    monkeypatch.setattr(push, "_git", flaky)
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True)
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done"
    assert m["branches"]["remote"] == "failed"
    assert "remote branch delete failed" in audit_actions(f)


def test_remote_delete_is_non_interactive_and_has_a_timeout(env, monkeypatch):  # noqa: F811
    env.configure()
    run_git(env.repo, "branch", "task/T-1")
    run_git(env.repo, "push", "-q", "origin", "task/T-1")
    seen = {}
    real = push.subprocess.run

    def spy(cmd, **kw):
        if "--delete" in cmd:
            seen.update(cmd=cmd, env=kw["env"], timeout=kw["timeout"])
        return real(cmd, **kw)

    monkeypatch.setattr(push.subprocess, "run", spy)
    out = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert out["outcome"] == "deleted"
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and seen["timeout"] == push.TIMEOUT_S
    assert not any(a in ("-f", "--force") for a in seen["cmd"])
    # the branch is gone now: a second delete is not an error (a local bare repo only warns, a server says "does not exist")
    again = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert again["outcome"] in ("deleted", "absent")


def test_remote_delete_refuses_main_and_a_wrong_remote(env, tmp_path):  # noqa: F811
    env.configure()
    assert push.delete_remote_branch(env.conn, env.project, "main", actor_type="human", actor_id="m")["outcome"] == "refused"
    env.configure(remote=str(tmp_path / "other.git"))
    run_git(env.repo, "branch", "task/T-2")
    assert push.delete_remote_branch(env.conn, env.project, "task/T-2", actor_type="human", actor_id="m")["outcome"] == "refused"
    assert run_git(env.bare, "rev-parse", "main")


DECISION = "### D-12: Keep merged branches?\n- Answer: Yes, we audit them.\n- Kind: question\n"


def settings(repo, **cfg):
    (repo / ".moshpit").mkdir(exist_ok=True)
    (repo / ".moshpit" / "project.yaml").write_text(yaml.safe_dump({"branches": cfg}))


@pytest.fixture
def proj(tmp_path, conn):
    repo = tmp_path / "pr"
    (repo / ".moshpit").mkdir(parents=True)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(repo),))
    conn.commit()
    return repo, {"id": "p", "repo_path": str(repo)}, conn


def test_opt_out_needs_a_live_decision(proj):
    repo, project, conn = proj
    args = (conn, project, "human", "m")
    assert merge.keep_branches(*args) is False  # no setting
    settings(repo, delete_merged=False)
    assert merge.keep_branches(*args) is False  # no decision named
    settings(repo, delete_merged=False, decision="D-12")
    assert merge.keep_branches(*args) is False  # decision does not exist
    (repo / ".moshpit" / "decisions.md").write_text(po.HEAD + "\n" + DECISION)
    assert merge.keep_branches(*args) is True  # live decision
    (repo / ".moshpit" / "decisions.md").write_text(po.HEAD + "\n" + DECISION + "- Replaced by: D-13\n")
    assert merge.keep_branches(*args) is False  # replaced
    settings(repo, delete_merged=True, decision="D-12")
    assert merge.keep_branches(*args) is False
    warnings = [e for e in __import__("moshpit.audit", fromlist=["x"]).list_events(conn, "p")[0] if e["action"] == "branch opt-out ignored"]
    assert len(warnings) == 3


def test_opt_out_keeps_the_branches_in_a_merge(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True, project_yaml={"delete_merged": False, "decision": "D-12"},
                                       decisions=po.HEAD + "\n" + DECISION)
    assert m["branches"] == {"local": "kept", "remote": "kept"}
    assert branch in run_git(f.repo, "branch", "--list").split()
    assert branch in run_git(bare, "branch", "--list", "task/*")


def test_opt_out_without_decision_is_ignored_in_a_merge(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True, project_yaml={"delete_merged": False})
    assert m["branches"] == {"local": "deleted", "remote": "deleted"}
    assert "branch opt-out ignored" in audit_actions(f)



def test_opt_out_decision_must_be_about_branches(proj):
    repo, project, conn = proj
    settings(repo, delete_merged=False, decision="D-12")
    (repo / ".moshpit" / "decisions.md").write_text(po.HEAD + "\n### D-12: Use dark mode?\n- Answer: Yes.\n")
    assert merge.keep_branches(conn, project, "human", "m") is False  # a live decision, but not about branches
