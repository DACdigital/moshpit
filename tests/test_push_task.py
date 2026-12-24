"""Push of a task branch with the guards of the main push. The remote is a local bare repo."""

import sqlite3

import pytest

from moshpit import audit
from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_repo_checks import URL, sx  # noqa: F401  (fixture)


def task_commit(env, msg="work"):
    run_git(env.repo, "checkout", "-q", "-B", "task/T-1", "main")
    return env.commit(msg)


def rows(env):
    return [e for e in audit.list_events(env.conn, "p")[0] if e["action"] == "forge push"]


def go(env, task_id="T-1"):
    return push.push_task_branch(env.conn, env.project, task_id)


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


def test_a_planted_pushurl_is_refused_and_reaches_no_repo(env):
    env.configure(branches=["task/*"])
    second = env.dir / "second.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(second))
    task_commit(env)
    run_git(env.repo, "config", "remote.origin.pushurl", str(second))
    out = go(env)
    assert out["outcome"] == "refused"
    assert run_git(second, "for-each-ref") == "" and run_git(env.bare, "branch", "--list", "task/*") == ""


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


def test_no_db_lock_is_held_during_the_network_calls(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    held = {}
    real = push._git

    def watch(repo, *a, **k):
        for stage in ("ls-remote", "push"):
            if stage in a:
                held.setdefault(stage, []).append(env.conn.in_transaction)
        return real(repo, *a, **k)
    monkeypatch.setattr(push, "_git", watch)
    go(env)
    assert held == {"ls-remote": [False], "push": [False]}


def test_the_push_waits_for_the_repo_lock(env):
    import threading

    env.configure(branches=["task/*"])
    sha = task_commit(env)
    done = threading.Event()
    result = []

    def worker():
        result.append(go(env))
        done.set()
    with push.REPO_LOCK:
        t = threading.Thread(target=worker)
        t.start()
        assert not done.wait(0.5), "the push ran while another thread held the repo lock"
        assert run_git(env.bare, "branch", "--list", "task/*") == ""
    t.join(30)
    assert done.is_set() and result[0]["outcome"] == "ok"
    assert run_git(env.bare, "rev-parse", "task/T-1") == sha


    # The repo config is read with the worktree added; a worktree path itself is refused (test_push_pinned_git_dir).


def test_every_network_call_carries_the_protocol_options(sx, monkeypatch):
    sx.configure(remote=URL, branches=["task/*"])
    task_commit(sx)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    assert go(sx)["outcome"] == "ok"
    net = [a for a in seen if "ls-remote" in a or "push" in a]
    assert len(net) == 2
    for argv in net:
        assert "protocol.allow=never" in argv and "protocol.ssh.allow=always" in argv and "gc.auto=0" in argv
        assert argv.index("protocol.allow=never") < argv.index("ls-remote" if "ls-remote" in argv else "push")
