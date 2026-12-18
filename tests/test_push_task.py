"""Push of a task branch with the guards of the main push. The remote is a local bare repo."""

import pytest

from moshpit import audit
from moshpit.integrations import config, push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)


def task_commit(env, msg="work"):
    run_git(env.repo, "checkout", "-q", "-B", "task/T-1", "main")
    return env.commit(msg)


def rows(env):
    return [e for e in audit.list_events(env.conn, "p")[0] if e["action"] == "forge push"]


def go(env, task_id="T-1"):
    return push.push_task_branch(env.conn, env.project, task_id)


@pytest.mark.parametrize("entry,branch,expected", [
    ("task/*", "task/T-12", True),
    ("task/*", "task/a/b", False),
    ("task/*", "taskx/1", False),
    ("task/*", "task/", False),
    ("task/*", "task", False),
    ("main", "main", True),
    ("main", "main2", False),
    ("release/v1/*", "release/v1/x", True),
])
def test_allow_list_matching(entry, branch, expected):
    assert push.branch_allowed([entry], branch) is expected


@pytest.mark.parametrize("bad", ["*", "/*", "task*", "ta*sk/x", "task/**", "task/*/x", "task/?", "task/[a]", "", 5])
def test_allow_list_rejects_other_wildcards(bad):
    with pytest.raises(config.ConfigError):
        push.branch_allowed([bad], "task/T-1")


def test_task_branch_is_pushed_and_audited(env):
    env.configure(branches=["main", "task/*"])
    sha = task_commit(env)
    out = go(env)
    assert out == {"ok": True, "outcome": "ok", "reason": ""}
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha
    (row,) = rows(env)
    assert row["detail"] == {"task": "T-1", "step": "push", "outcome": "ok", "reason": ""}


def test_second_push_without_new_commits_is_skipped(env):
    env.configure(branches=["task/*"])
    task_commit(env)
    assert go(env)["outcome"] == "ok"
    out = go(env)
    assert out["ok"] is True and out["outcome"] == "skipped"
    assert [r["detail"]["outcome"] for r in rows(env)] == ["skipped", "ok"]


def test_new_commit_after_a_push_goes_through(env):
    env.configure(branches=["task/*"])
    task_commit(env)
    go(env)
    sha = env.commit("second")
    assert go(env)["outcome"] == "ok"
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha


def test_rewritten_history_is_refused_and_never_forced(env):
    env.configure(branches=["task/*"])
    first = task_commit(env)
    go(env)
    run_git(env.repo, "commit", "-q", "--amend", "-m", "rewritten")
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "refused" and "fast-forward" in out["reason"]
    assert run_git(env.bare, "rev-parse", "task/T-1") == first
    assert rows(env)[0]["detail"]["outcome"] == "refused"


def test_a_rejected_push_with_a_stale_tracking_ref_is_refused(env):
    env.configure(branches=["task/*"])
    first = task_commit(env)
    go(env)
    run_git(env.repo, "update-ref", "-d", "refs/remotes/origin/task/T-1")
    run_git(env.repo, "commit", "-q", "--amend", "-m", "rewritten")
    out = go(env)
    assert out["outcome"] == "refused" and "fast-forward" in out["reason"]
    assert run_git(env.bare, "rev-parse", "task/T-1") == first


def test_branch_not_on_the_list_is_refused_without_running_git(env, monkeypatch):
    env.configure(branches=["main"])
    task_commit(env)
    calls = []
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: calls.append(a))
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "refused" and "not allowed" in out["reason"]
    assert calls == []
    assert rows(env)[0]["detail"]["outcome"] == "refused"


def test_wrong_origin_is_refused(env):
    env.configure(branches=["task/*"], remote="git@example.com:other/repo.git")
    task_commit(env)
    out = go(env)
    assert out["outcome"] == "refused" and "configured remote" in out["reason"]
    assert run_git(env.bare, "branch", "--list", "task/*") == ""


def test_no_push_config_is_refused_and_a_bad_pattern_never_raises(env):
    task_commit(env)
    assert go(env)["outcome"] == "refused"
    env.configure(branches=["task*"])
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "refused" and "push.branches is invalid" in out["reason"]


def test_missing_local_branch_fails_without_raising(env):
    env.configure(branches=["task/*"])
    out = go(env, "T-99")
    assert out["ok"] is False and out["outcome"] == "failed"


def test_argv_is_explicit_and_has_no_force(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    go(env)
    (pushed,) = [a for a in seen if "push" in a]
    assert "core.hooksPath=/dev/null" in pushed
    assert pushed[-3:] == ["push", "origin", "refs/heads/task/T-1:refs/heads/task/T-1"]
    assert not any(a in ("-f", "--force") or a.startswith("+") or ":+" in a for a in pushed)


def test_audit_reason_has_no_absolute_path(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    home = str(__import__("pathlib").Path.home())

    class R:
        returncode, stdout, stderr = 1, "", f"fatal: cannot open {home}/secret/key"
    real = push._git
    monkeypatch.setattr(push, "_git", lambda repo, *a, env=None: R() if "push" in a else real(repo, *a, env=env))
    out = go(env)
    assert out["outcome"] == "failed" and home not in out["reason"]
    assert home not in str(rows(env)[0]["detail"])


def test_no_db_lock_is_held_during_the_push(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    held = []
    real = push._git

    def watch(repo, *a, **k):
        if "push" in a:
            held.append(env.conn.in_transaction)
        return real(repo, *a, **k)
    monkeypatch.setattr(push, "_git", watch)
    go(env)
    assert held == [False]


def test_main_push_and_delete_protection_are_unchanged(env):
    env.configure(branches=["main", "task/*"])
    sha = env.commit()
    assert env.run(sha)["outcome"] == "pushed"
    out = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert out["outcome"] != "refused"
    env.configure(branches=["main", "task/T-2"])
    out = push.delete_remote_branch(env.conn, env.project, "task/T-2", actor_type="human", actor_id="m")
    assert out["outcome"] == "refused"
