"""Push of a task branch with the guards of the main push. The remote is a local bare repo."""

import sqlite3

import pytest

from moshpit import audit, gitsafe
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


@pytest.mark.parametrize("key,value", [
    ("push.followTags", "true"), ("push.recurseSubmodules", "on-demand"), ("push.pushOption", "x"),
    ("push.default", "matching"), ("remote.origin.mirror", "true"),
    ("remote.origin.push", "refs/heads/*:refs/heads/*"), ("remote.origin.tagOpt", "--tags"),
    ("core.sshCommand", "touch FAKE-marker"), ("credential.helper", "touch FAKE-marker"),
    ("core.hooksPath", "/FAKE/hooks"), ("core.fsmonitor", "touch FAKE-marker"), ("alias.push", "!touch FAKE-marker"),
])
def test_any_key_outside_the_allow_list_is_refused_and_moves_nothing(env, key, value):
    env.configure(branches=["task/*"])
    second = env.dir / "second.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(second))
    task_commit(env)
    run_git(env.repo, "config", "--add", key, value)
    out = go(env)
    assert out["outcome"] == "refused" and f"{key.split('.')[0]}.* key" in out["reason"], out
    assert key.lower() not in out["reason"].lower() and value not in out["reason"], out
    assert run_git(env.bare, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/main"]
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


def test_the_push_never_sends_tags_even_with_the_flags_alone(env, monkeypatch):
    env.configure(branches=["task/*"])
    task_commit(env)
    run_git(env.repo, "tag", "-a", "v9", "-m", "t")
    monkeypatch.setattr(push, "_config_problem", lambda *a, **k: None)  # isolate the flags from the allow list
    run_git(env.repo, "config", "push.followTags", "true")
    assert go(env)["outcome"] == "ok"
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


def test_the_insteadof_refusal_holds_on_its_own(env, monkeypatch):
    """With the allow list out of the way, a pushInsteadOf rewrite of the pushurl is still refused: the url check
    sees the pushurl itself, but the push applies the rewrite to it."""
    env.configure(branches=["task/*"])
    task_commit(env)
    other = env.dir / "other.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(other))
    run_git(env.repo, "config", "remote.origin.pushurl", str(env.bare))
    run_git(env.repo, "config", f"url.{other}.pushInsteadOf", str(env.bare))
    monkeypatch.setattr(push, "_config_problem", lambda *a, **k: None)
    out = go(env)
    assert out["outcome"] == "refused" and "rewrites remote URLs" in out["reason"], out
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


URL = "git@forge.invalid:org/repo.git"
FAKE_SSH = """#!/bin/sh
# Like sshd: run the requested command, with the repo path swapped for the local bare repo. No network.
for a; do cmd=$a; done
exec sh -c "$(printf '%s' "$cmd" | sed "s#'[^']*'\\$#'@BARE@'#")"
"""


@pytest.fixture
def sx(env, monkeypatch):
    """`env` with an ssh-form remote (git ignores remote names that start with '/', so a path would hide bugs)."""
    bindir = env.dir / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(FAKE_SSH.replace("@BARE@", str(env.bare)))
    ssh.chmod(0o755)
    monkeypatch.setattr(gitsafe, "SSH", str(ssh))  # the runner's test seam: it names ssh by its full path
    run_git(env.repo, "remote", "set-url", "origin", URL)
    env.configure(remote=URL, branches=["task/*"])
    env.marker = env.dir / "ran"
    env.evil = env.dir / "evil.git"
    run_git(env.dir, "init", "-q", "--bare", "-b", "main", str(env.evil))
    return env


def contained(sx, out):
    """Nothing ran, nothing reached the evil repo or the real one, the outcome is refused, no value is echoed."""
    assert out["outcome"] == "refused", out
    assert not sx.marker.exists()
    assert run_git(sx.evil, "for-each-ref") == ""
    assert run_git(sx.bare, "branch", "--list", "task/*") == ""
    assert str(sx.marker) not in out["reason"] and str(sx.evil) not in out["reason"]


def test_an_ssh_form_remote_is_pushed_through_the_fake_ssh(sx):
    sha = task_commit(sx)
    assert go(sx)["outcome"] == "ok"
    assert run_git(sx.bare, "rev-parse", "task/T-1") == sha


def test_the_keys_of_a_normal_repo_are_allowed(sx):
    sha = task_commit(sx)
    for k, v in (("user.name", "FAKE po"), ("user.email", "FAKE@example.invalid"), ("branch.main.remote", "origin"),
                 ("branch.main.merge", "refs/heads/main"), ("branch.task/T-1.rebase", "true"),
                 ("core.ignorecase", "false"), ("core.autocrlf", "false"),
                 ("core.eol", "lf"), ("core.precomposeunicode", "true"), ("extensions.worktreeConfig", "true")):
        run_git(sx.repo, "config", k, v)
    out = go(sx)
    assert out["outcome"] == "ok", out
    assert run_git(sx.bare, "rev-parse", "task/T-1") == sha


def test_moshpits_own_repo_setup_writes_only_allowed_keys(tmp_path):
    from moshpit import template

    repo = tmp_path / "fresh"
    template.git_init(repo, "demo")
    run_git(repo, "remote", "add", "origin", URL)
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(tmp_path / "wt"), "main")
    env = push._env({"key": "~/.ssh/FAKE"})
    assert push._config_problem(repo, env) is None
    # The repo config is read with the worktree added; a worktree path itself is refused (test_push_pinned_git_dir).


def plant_remote_url(sx):
    run_git(sx.repo, "config", f"remote.{URL}.url", str(sx.evil))


def plant_pushurl(sx):
    run_git(sx.repo, "config", f"remote.{URL}.pushurl", str(sx.evil))


def plant_uploadpack(sx):
    run_git(sx.repo, "config", f"remote.{URL}.uploadpack", f"touch {sx.marker}; git-upload-pack")


def plant_receivepack(sx):
    run_git(sx.repo, "config", f"remote.{URL}.receivepack", f"touch {sx.marker}; git-receive-pack")


def plant_origin_uploadpack(sx):
    run_git(sx.repo, "config", "remote.origin.uploadpack", f"touch {sx.marker}; git-upload-pack")


def plant_origin_receivepack(sx):
    run_git(sx.repo, "config", "remote.origin.receivepack", f"touch {sx.marker}; git-receive-pack")


def plant_ext(sx):
    script = sx.dir / "mark.sh"  # ext:: splits on spaces and has no quoting, so the command is a script
    script.write_text(f"#!/bin/sh\ntouch {sx.marker}\n")
    script.chmod(0o755)
    run_git(sx.repo, "config", "protocol.allow", "always")
    run_git(sx.repo, "config", f"remote.{URL}.url", f"ext::{script}")


def plant_include_with_unknown_key(sx):
    inc = sx.dir / "inc.cfg"
    inc.write_text(f'[remote "{URL}"]\n\tuploadpack = touch {sx.marker}; git-upload-pack\n')
    run_git(sx.repo, "config", "include.path", str(inc))


def plant_worktree_config(sx):
    run_git(sx.repo, "config", "extensions.worktreeConfig", "true")
    run_git(sx.repo, "config", "--worktree", f"remote.{URL}.url", str(sx.evil))


def plant_unknown_key_in_include(sx):
    inc = sx.dir / "inc.cfg"
    inc.write_text("[core]\n\tFAKEunknown = 1\n")
    run_git(sx.repo, "config", "include.path", str(inc))


PLANTS = [plant_remote_url, plant_pushurl, plant_uploadpack, plant_receivepack, plant_origin_uploadpack,
          plant_origin_receivepack, plant_ext, plant_include_with_unknown_key, plant_worktree_config,
          plant_unknown_key_in_include]


@pytest.mark.parametrize("plant", PLANTS, ids=lambda p: p.__name__)
def test_a_planted_route_to_another_destination_or_to_code_is_refused(sx, plant):
    task_commit(sx)
    plant(sx)
    contained(sx, go(sx))


@pytest.mark.parametrize("plant", [plant_remote_url, plant_pushurl, plant_ext], ids=lambda p: p.__name__)
def test_the_protocol_options_hold_without_the_config_guard(sx, monkeypatch, plant):
    """Defense in depth: even when the allow list is out of the way, `protocol.allow=never` stops ext:: and file
    URLs (a local path would run uploadpack/receivepack in our own process), so nothing ran or reached evil."""
    task_commit(sx)
    plant(sx)
    monkeypatch.setattr(push, "EXTRA_PROTOCOLS", ())  # production setting: ssh only
    monkeypatch.setattr(push, "_config_problem", lambda *a, **k: None)
    out = go(sx)
    assert out["outcome"] != "ok", out
    assert not sx.marker.exists()
    assert run_git(sx.evil, "for-each-ref") == ""


def test_every_network_call_carries_the_protocol_options(sx, monkeypatch):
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


def test_the_file_protocol_is_off_in_production():
    import subprocess
    import sys

    out = subprocess.run([sys.executable, "-I", "-c", "from moshpit.integrations import push; print(push.EXTRA_PROTOCOLS)"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == "()"
    assert "protocol.file.allow=always" not in push._net_opts(())
    assert "protocol.file.allow=always" in push._net_opts(("file",))


def test_the_config_is_read_before_any_network_call(sx, monkeypatch):
    task_commit(sx)
    plant_uploadpack(sx)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    contained(sx, go(sx))
    assert not [a for a in seen if "ls-remote" in a or "push" in a]
    (listing,) = [a for a in seen if "--show-origin" in a]
    assert "--list" in listing and "--show-scope" in listing


def test_main_push_and_delete_protection_are_unchanged(env):
    env.configure(branches=["main", "task/*"])
    sha = env.commit()
    assert env.run(sha)["outcome"] == "pushed"
    out = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert out["outcome"] != "refused"
    env.configure(branches=["main", "task/T-2"])
    out = push.delete_remote_branch(env.conn, env.project, "task/T-2", actor_type="human", actor_id="m")
    assert out["outcome"] == "refused"
