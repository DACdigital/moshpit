"""Guarded push after a merge. The remote is a local bare repo; nothing touches the network or ssh keys."""

import subprocess
from pathlib import Path

import pytest
import yaml

from moshpit import audit
from moshpit.integrations import push
from tests.conftest import fake_push_files, run_git
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixtures and helper)
from tests.test_flow import flow  # noqa: F401


class Bus:
    def __init__(self):
        self.events = []

    def publish(self, ev):
        self.events.append(ev)


@pytest.fixture
def env(tmp_path, repo, conn, data_dir):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")  # the test's own setup push, to a local path
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(repo),))
    conn.commit()

    class E:
        pass
    e = E()
    e.bare, e.repo, e.conn, e.bus, e.dir = bare, repo, conn, Bus(), data_dir
    e.project = {"id": "p", "repo_path": str(repo), "main_branch": "main"}
    key = fake_push_files(tmp_path, data_dir, "p")

    def configure(**over):
        cfg = {"remote": str(bare), "key": key, "branches": ["main"], **over}
        (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {"push": cfg}}))
    e.configure = configure

    def commit(msg="more"):
        (repo / "f.txt").write_text(msg)
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-q", "-m", msg)
        return run_git(repo, "rev-parse", "HEAD")
    e.commit = commit
    e.actions = lambda: [x["action"] for x in audit.list_events(conn, "p")[0]]
    e.run = lambda sha: push.push_after_merge(conn, e.bus, e.project, sha, actor_type="human", actor_id="alex")
    return e


def test_push_off_without_config(env):
    sha = env.commit()
    assert env.run(sha)["outcome"] == "off"
    assert env.actions() == []
    assert run_git(env.bare, "rev-parse", "main") != sha


def test_an_unreadable_config_is_reported_and_never_raises(env):
    (env.dir / "integrations.yaml").write_bytes(b"p:\n  push: \xff\xfe\x00bad\n")
    out = env.run(env.commit())
    assert out["outcome"] == "failed" and "integrations.yaml" in out["error"]
    assert "push failed" in env.actions()
    gone = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "failed" and "integrations.yaml" in gone["error"]


def test_push_succeeds_and_is_audited(env):
    env.configure()
    old = run_git(env.repo, "rev-parse", "HEAD")
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "pushed" and out["old"] == old and out["new"] == sha
    assert run_git(env.bare, "rev-parse", "main") == sha
    ev = audit.list_events(env.conn, "p")[0][0]
    assert ev["action"] == "pushed" and ev["actor_id"] == "alex"
    assert ev["detail"]["remote"] == str(env.bare) and ev["detail"]["ref"] == "refs/heads/main"
    assert ev["detail"]["range"] == f"{old[:8]}..{sha[:8]}"
    assert env.bus.events[-1]["kind"] == "push" and env.bus.events[-1]["outcome"] == "pushed"


def test_origin_url_must_equal_the_configured_remote(env, tmp_path):
    env.configure(remote=str(tmp_path / "other.git"))
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "refused" and "origin" in out["reason"]
    assert env.actions() == ["push refused"]
    assert run_git(env.bare, "rev-parse", "main") != sha


def test_a_pushurl_elsewhere_is_refused(env, tmp_path):
    """Merged work could set remote.origin.pushurl in the repo config: the push must not follow it."""
    env.configure()
    other = tmp_path / "elsewhere.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(other)], check=True)
    run_git(env.repo, "config", "remote.origin.pushurl", str(other))
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "refused" and "remote.* key" in out["reason"] and "elsewhere" not in out["reason"]
    assert "pushurl" not in out["reason"]
    assert subprocess.run(["git", "-C", str(other), "rev-parse", "main"], capture_output=True).returncode != 0


@pytest.mark.parametrize("key,value", [
    ("remote.origin.uploadpack", "touch FAKE-marker; git-upload-pack"),
    ("remote.origin.receivepack", "touch FAKE-marker; git-receive-pack"),
    ("protocol.allow", "always"), ("core.sshCommand", "touch FAKE-marker"), ("url.FAKE.insteadOf", "FAKE2"),
])
def test_main_push_and_delete_are_refused_on_a_config_key_outside_the_allow_list(env, key, value):
    env.configure(branches=["main", "task/*"])
    run_git(env.repo, "config", key, value)
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "refused" and f"{key.split('.')[0]}.* key" in out["reason"], out
    assert key.lower() not in out["reason"].lower() and value not in out["reason"], out
    assert run_git(env.bare, "rev-parse", "main") != sha
    gone = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "refused" and f"{key.split('.')[0]}.* key" in gone["reason"]


def test_main_push_and_delete_carry_the_protocol_options(env, monkeypatch):
    env.configure(branches=["main", "task/*"])
    seen = []
    real = subprocess.run

    def spy(cmd, **kw):
        if "push" in cmd:
            assert "IdentitiesOnly=yes" in kw["env"]["GIT_SSH_COMMAND"]  # the push's own, not the switch-off
            seen.append(cmd)
        return real(cmd, **kw)
    monkeypatch.setattr(push.subprocess, "run", spy)
    env.run(env.commit())
    push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert len(seen) == 2
    for cmd in seen:
        assert "protocol.allow=never" in cmd and "protocol.ssh.allow=always" in cmd and "gc.auto=0" in cmd
        assert cmd.index("protocol.allow=never") < cmd.index("push")


def test_repo_hooks_do_not_run_on_push(env):
    """A pre-push hook would run outside the sandbox with the deploy key path in its env."""
    env.configure()
    hook = env.repo / ".git" / "hooks" / "pre-push"
    marker = env.dir / "hook-ran"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
    hook.chmod(0o755)
    sha = env.commit()
    assert env.run(sha)["outcome"] == "pushed"
    assert not marker.exists()


def test_branch_must_be_in_the_allow_list(env):
    env.configure(branches=["release"])
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "refused" and "allow list" in out["reason"]
    assert env.actions() == ["push refused"]
    assert run_git(env.bare, "rev-parse", "main") != sha


def test_argv_never_forces():
    for b in ("main", "+main", "x:+y"):
        try:
            argv = push.build_argv(b)
        except push.PushRefused:
            continue
        assert argv[-2:] == ["origin", f"refs/heads/{b}:refs/heads/{b}"] and "push" in argv
        assert not any(a.startswith(("+", "--force", "-f")) or ":+" in a for a in argv)
    assert "--force-with-lease" not in " ".join(push.build_argv("main"))


def test_real_command_has_no_force_and_sets_ssh_command(env, monkeypatch):
    env.configure()
    seen = []
    real = subprocess.run

    def spy(cmd, **kw):
        if "push" in cmd:
            seen.append((cmd, kw.get("env")))
        return real(cmd, **kw)
    monkeypatch.setattr(push.subprocess, "run", spy)
    sha = env.commit()
    env.run(sha)
    (cmd, e), = seen
    assert cmd[-2:] == ["origin", f"{sha}:refs/heads/main"] and "push" in cmd
    assert not any(a in ("-f", "--force") or a.startswith(("--force", "+")) for a in cmd)
    assert "fake_deploy" in e["GIT_SSH_COMMAND"] and "IdentitiesOnly=yes" in e["GIT_SSH_COMMAND"]


def test_non_fast_forward_is_not_retried_or_forced(env, tmp_path):
    env.configure()
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(env.bare), str(other)], check=True)
    (other / "x.txt").write_text("x")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "elsewhere")
    run_git(other, "push", "-q", "origin", "main")
    theirs = run_git(env.bare, "rev-parse", "main")
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "failed" and out["output"]
    assert run_git(env.bare, "rev-parse", "main") == theirs  # not overwritten
    assert env.actions() == ["push failed"]
    assert env.bus.events[-1]["kind"] == "push" and env.bus.events[-1]["outcome"] == "failed"


def test_merge_stays_done_when_the_push_fails(build_flow, tmp_path, data_dir):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    run_git(f.repo, "remote", "add", "origin", str(bare))
    key = fake_push_files(tmp_path, data_dir, "demo")
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump(
        {"demo": {"push": {"remote": str(tmp_path / "wrong.git"), "key": key, "branches": ["main"]}}}))
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    d = f.ok(f.decide(res["approval"]["id"]))
    assert d["effects"]["merge"]["outcome"] == "merged"
    assert f.task(tid)["status"] == "done"
    acts = [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]
    assert "push refused" in acts and "merged task" in acts
    # fix the remote: the next merge pushes
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump(
        {"demo": {"push": {"remote": str(bare), "key": key, "branches": ["main"]}}}))
    sha = f.git("rev-parse", "HEAD")
    with f.c.app.state.flow.conn() as c:
        out = push.push_after_merge(c, None, {"id": "demo", "repo_path": str(f.repo), "main_branch": "main"}, sha,
                                    actor_type="human", actor_id="m")
    assert out["outcome"] == "pushed" and run_git(bare, "rev-parse", "main") == sha


@pytest.mark.parametrize("where", ["config", "attributes", "the sent commit"])
def test_the_main_of_a_project_that_uses_git_lfs_is_not_pushed(env, where):
    env.configure()
    before = run_git(env.bare, "rev-parse", "main")
    repo = Path(env.project["repo_path"])
    if where != "config":
        (repo / ".gitattributes").write_text("*.bin filter=lfs\n")
        run_git(repo, "add", ".gitattributes")
    sha = env.commit()
    if where == "config":
        run_git(repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    elif where == "the sent commit":  # main no longer names lfs
        run_git(repo, "rm", "-q", ".gitattributes")
        run_git(repo, "commit", "-qm", "attributes gone")
    out = env.run(sha)
    assert out["outcome"] == "refused" and "uses git-lfs" in out["reason"]
    assert run_git(env.bare, "rev-parse", "main") == before
