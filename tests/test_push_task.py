"""Push of a task branch with the guards of the main push. The remote is a local bare repo."""

import sqlite3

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


def test_branch_not_on_the_list_is_skipped_without_running_git(env, monkeypatch):
    env.configure(branches=["main"])
    task_commit(env)
    calls = []
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: calls.append(a))
    out = go(env)
    assert out["outcome"] == "skipped" and out["reason"] == "branch not allowed"
    assert calls == []
    monkeypatch.undo()
    assert rows(env)[0]["detail"]["outcome"] == "skipped"
    assert run_git(env.bare, "branch", "--list", "task/*") == ""


@pytest.mark.parametrize("bad", ["x:main", "*", "-x", "a..b", "a b", "", "a/b", "x.lock", "x.", "a?b", "a[b", "a~1", "a^b",
                                 ".hidden", "a\nb"])
def test_a_bad_task_id_is_refused_without_running_git(env, monkeypatch, bad):
    env.configure(branches=["main", "task/*", "x:main"])
    task_commit(env)
    calls = []
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: calls.append(a))
    out = go(env, bad)
    assert out["ok"] is False and out["outcome"] == "refused"
    assert calls == []


@pytest.mark.parametrize("branch", ["task/x:main", "task/a b", "task/a*", "task/a?", "task/a[b", "task/a~1", "task/a^b"])
def test_branch_allowed_rejects_ref_syntax_characters(branch):
    assert push.branch_allowed(["task/*"], branch) is False


def test_an_id_that_looks_like_a_refspec_moves_nothing(env):
    env.configure(branches=["main", "task/*"])
    task_commit(env)
    main_before = run_git(env.bare, "rev-parse", "main")
    assert go(env, "x:main")["outcome"] == "refused"
    assert run_git(env.bare, "rev-parse", "main") == main_before


def test_branch_deleted_on_the_forge_is_pushed_again(env):
    env.configure(branches=["task/*"])
    sha = task_commit(env)
    assert go(env)["outcome"] == "ok"
    run_git(env.bare, "update-ref", "-d", "refs/heads/task/T-1")  # a human deletes it on the forge
    out = go(env)
    assert out["outcome"] == "ok", out
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha


def test_skipped_is_decided_from_the_remote_not_the_tracking_ref(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    go(env)
    # A stale tracking ref says "up to date" while the forge no longer has the branch.
    run_git(env.repo, "update-ref", "refs/remotes/origin/task/T-1", "refs/heads/task/T-1")
    run_git(env.bare, "update-ref", "-d", "refs/heads/task/T-1")
    assert go(env)["outcome"] == "ok"
    # No tracking ref at all, but the forge has the commit: nothing is pushed.
    run_git(env.repo, "update-ref", "-d", "refs/remotes/origin/task/T-1")
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    out = go(env)
    assert out["outcome"] == "skipped"
    assert not any("push" in a for a in seen)


def test_hostile_repo_config_moves_only_the_task_branch(env):
    env.configure(branches=["task/*"])
    second = env.dir / "second.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(second))
    sha = task_commit(env)
    run_git(env.repo, "tag", "-a", "v9", "-m", "t")
    run_git(env.repo, "branch", "other", "main")
    main_before = run_git(env.bare, "rev-parse", "main")
    for k, v in (("push.followTags", "true"), ("push.recurseSubmodules", "on-demand"), ("push.pushOption", "x"),
                 ("push.default", "matching"), ("remote.origin.mirror", "true"),
                 ("remote.origin.push", "refs/heads/*:refs/heads/*"), ("remote.origin.tagOpt", "--tags")):
        run_git(env.repo, "config", "--add", k, v)
    out = go(env)
    assert out["outcome"] == "ok", out
    assert run_git(env.bare, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/main", "refs/heads/task/T-1"]
    assert run_git(env.bare, "rev-parse", "main") == main_before
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha
    assert run_git(second, "for-each-ref") == ""


def test_a_planted_pushurl_is_refused_and_reaches_no_repo(env):
    env.configure(branches=["task/*"])
    second = env.dir / "second.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(second))
    task_commit(env)
    run_git(env.repo, "config", "remote.origin.pushurl", str(second))
    out = go(env)
    assert out["outcome"] == "refused"
    assert run_git(second, "for-each-ref") == "" and run_git(env.bare, "branch", "--list", "task/*") == ""


def test_repo_config_cannot_push_tags(env):
    env.configure(branches=["task/*"])
    task_commit(env)
    run_git(env.repo, "tag", "-a", "v9", "-m", "t")
    run_git(env.repo, "config", "push.followTags", "true")
    go(env)
    assert run_git(env.bare, "tag", "--list") == ""


def test_url_rewrites_in_repo_config_are_refused(env):
    env.configure(branches=["task/*"])
    task_commit(env)
    other = env.dir / "other.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(other))
    run_git(env.repo, "config", f"url.{other}.insteadOf", str(env.bare))
    out = go(env)
    assert out["outcome"] == "refused"
    assert run_git(other, "for-each-ref") == "" and run_git(env.bare, "branch", "--list", "task/*") == ""


def test_git_never_sees_forge_or_config_env(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    monkeypatch.setenv("MOSHPIT_FORGE_TOKEN", "FAKE-forge-token")
    monkeypatch.setenv("MOSHPIT_PRODUCT_TOKEN", "FAKE-product-token")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "push.followTags")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "FAKE Person")
    envs = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        envs.append(k.get("env"))
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    assert go(env)["outcome"] == "ok"
    assert envs and all(e is not None for e in envs)
    for e in envs:
        assert not [k for k in e if k.startswith(("MOSHPIT_FORGE_", "MOSHPIT_PRODUCT_", "GIT_CONFIG_KEY", "GIT_CONFIG_VALUE"))]
        assert "GIT_CONFIG_COUNT" not in e and "GIT_AUTHOR_NAME" not in e
        assert e["GIT_CONFIG_NOSYSTEM"] == "1" and e["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert e["GIT_TERMINAL_PROMPT"] == "0" and "IdentitiesOnly=yes" in e["GIT_SSH_COMMAND"]


def test_open_caller_transaction_is_not_rolled_back_and_nothing_is_pushed(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    env.conn.execute("BEGIN")
    env.conn.execute("CREATE TABLE probe (x)")
    calls = []
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: calls.append(a))
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "failed" and "transaction" in out["reason"]
    assert calls == []
    monkeypatch.undo()
    assert env.conn.in_transaction
    assert env.conn.execute("SELECT name FROM sqlite_master WHERE name='probe'").fetchone()
    assert run_git(env.bare, "branch", "--list", "task/*") == ""


def test_an_error_reading_the_config_is_failed_and_never_raises(env, monkeypatch):
    task_commit(env)

    def boom(*a, **k):
        raise RuntimeError("FAKE config explosion")
    monkeypatch.setattr(push.config, "section", boom)
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "failed" and "RuntimeError" in out["reason"]
    assert rows(env)[0]["detail"]["outcome"] == "failed"


@pytest.mark.parametrize("stage", ["ls-remote", "push"])
def test_a_timeout_is_failed_and_never_raises(env, monkeypatch, stage):
    env.configure(branches=["task/*"])
    task_commit(env)
    real = push._git

    def slow(repo, *a, **k):
        if stage in a:
            raise push.subprocess.TimeoutExpired("git", 1)
        return real(repo, *a, **k)
    monkeypatch.setattr(push, "_git", slow)
    out = go(env)
    assert out["ok"] is False and out["outcome"] == "failed" and "TimeoutExpired" in out["reason"]
    assert rows(env)[0]["detail"]["outcome"] == "failed"


def test_a_push_that_worked_stays_ok_when_the_audit_write_fails(env, monkeypatch):
    env.configure(branches=["task/*"])
    sha = task_commit(env)

    def boom(*a, **k):
        raise sqlite3.OperationalError("FAKE disk full")
    monkeypatch.setattr(push.audit, "record", boom)
    out = go(env)
    assert out["ok"] is True and out["outcome"] == "ok" and "audit write failed" in out["reason"]
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha
    assert not env.conn.in_transaction


def test_a_concurrent_writer_does_not_turn_a_good_push_into_a_failure(env, tmp_path):
    env.configure(branches=["task/*"])
    sha = task_commit(env)
    env.conn.execute("PRAGMA busy_timeout = 0")
    db_file = env.conn.execute("PRAGMA database_list").fetchone()[2]
    other = sqlite3.connect(db_file, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        out = go(env)
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert out["ok"] is True and out["outcome"] == "ok" and "audit write failed" in out["reason"]
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha


def test_a_repo_path_outside_home_is_scrubbed_from_the_audit_row(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    repo = str(env.repo)

    class R:
        returncode, stdout, stderr = 1, "", f"fatal: cannot lock {repo}/.git/index and {env.bare}/objects"
    real = push._git
    monkeypatch.setattr(push, "_git", lambda r, *a, env=None: R() if "push" in a else real(r, *a, env=env))
    out = go(env)
    assert out["outcome"] == "failed" and repo not in out["reason"]
    assert repo not in str(rows(env)[0]["detail"])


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
    sha = run_git(env.repo, "rev-parse", "refs/heads/task/T-1")
    assert "core.hooksPath=/dev/null" in pushed
    for flag in ("push.pushOption=", "push.gpgSign=false", "--no-follow-tags", "--recurse-submodules=no"):
        assert flag in pushed
    assert pushed[-2:] == [str(env.bare), f"{sha}:refs/heads/task/T-1"]  # the URL, not the name "origin"
    assert "origin" not in pushed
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
