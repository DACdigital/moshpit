"""The repo config the push guard allows, what it refuses, and what a refusal may say (no key text, no value)."""

import hashlib
import json
import re

import pytest

from moshpit import audit
from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import go, rows, sx, task_commit  # noqa: F401  (fixtures and helpers)

SECRET_KEYS = [
    ("url.https://x:FAKE-SECRET@h/.insteadOf", "url"),
    ("http.https://x:FAKE-SECRET@h/.extraHeader", "http"),
]


def everything(env):
    """All the text a person could read: the audit rows and every bus event."""
    return json.dumps([audit.list_events(env.conn, "p")[0], env.bus.events], default=str)


def assert_names_only_a_category(text, key, section):
    assert "FAKE-SECRET" not in text and "https://" not in text and "@h" not in text, text
    assert f"{section}.* key" in text
    head, _, variable = key.rpartition(".")  # git lists the variable name in lower case
    assert hashlib.sha256(f"{head}.{variable.lower()}".encode()).hexdigest()[:8] in text


@pytest.mark.parametrize("key,section", SECRET_KEYS)
def test_a_task_push_refusal_carries_no_key_and_no_value(sx, key, section):
    task_commit(sx)
    run_git(sx.repo, "config", key, "v-FAKE-SECRET")
    out = go(sx)
    assert out["outcome"] == "refused", out
    assert_names_only_a_category(out["reason"], key, section)
    assert rows(sx), "the refusal is audited"
    assert "FAKE-SECRET" not in json.dumps([audit.list_events(sx.conn, "p")[0]], default=str)


@pytest.mark.parametrize("key,section", SECRET_KEYS)
def test_a_main_push_refusal_carries_no_key_and_no_value(env, key, section):
    env.configure(branches=["main", "task/*"])
    run_git(env.repo, "config", key, "v-FAKE-SECRET")
    out = env.run(env.commit())
    assert out["outcome"] == "refused", out
    assert_names_only_a_category(out["reason"], key, section)
    assert env.bus.events and env.bus.events[-1]["kind"] == "push"
    gone = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="m")
    assert gone["outcome"] == "refused"
    assert_names_only_a_category(gone["reason"], key, section)
    text = everything(env)
    assert "FAKE-SECRET" not in text and "https://" not in text


def test_two_refusals_can_be_told_apart_by_their_id(sx):
    task_commit(sx)
    ids = []
    for key in ("url.https://x:FAKE-A@h/.insteadOf", "url.https://x:FAKE-B@h/.insteadOf"):
        run_git(sx.repo, "config", key, "v")
        ids.append(re.search(r"id ([0-9a-f]{8})", go(sx)["reason"]).group(1))
        run_git(sx.repo, "config", "--unset-all", key)
    assert ids[0] != ids[1]


def test_a_wrong_origin_url_with_a_token_is_not_echoed_by_the_main_push(env):
    env.configure()
    run_git(env.repo, "remote", "set-url", "origin", "https://x:FAKE-SECRET@h/r.git")
    out = env.run(env.commit())
    assert out["outcome"] == "refused" and "FAKE-SECRET" not in everything(env) + out["reason"]


def test_a_wrong_origin_url_with_a_token_is_not_echoed_by_the_task_push(sx):
    task_commit(sx)
    run_git(sx.repo, "remote", "set-url", "origin", "https://x:FAKE-SECRET@h/r.git")
    out = go(sx)
    assert out["outcome"] == "refused" and "configured remote" in out["reason"]
    assert "FAKE-SECRET" not in json.dumps([out, audit.list_events(sx.conn, "p")[0]], default=str)


# Keys an ordinary repo has. The push reads none of them for its destination: it uses the configured URL and an
# explicit refspec, never the remote name or a submodule.
HARMLESS = [
    ("remote.upstream.url", "git@elsewhere.invalid:o/r.git"), ("remote.upstream.fetch", "+refs/heads/*:refs/remotes/upstream/*"),
    ("submodule.lib.url", "git@elsewhere.invalid:o/lib.git"), ("submodule.lib.path", "lib"), ("submodule.lib.active", "true"),
    ("submodule.active", "."), ("core.symlinks", "true"), ("core.sparsecheckout", "true"),
    ("core.sparsecheckoutcone", "true"), ("core.sharedrepository", "umask"), ("extensions.refstorage", "files"),
    ("lfs.repositoryformatversion", "0"), ("pull.rebase", "true"), ("remote.origin.promisor", "true"),
    ("remote.origin.partialclonefilter", "blob:none"),
]


# extensions.refstorage is left out of the two full-push tests below. A repo with it at format version 0 is one git
# 2.45+ ignores ("repo version is 0, but v1-only extension found": every later `git config` exits 128), while git
# before 2.45 refuses the version-1 repo that would make it valid. No repo can carry it on both, so a push cannot
# be driven through it on both. The key stays in HARMLESS for test_each_harmless_key_is_allowed.
# So CI never pushes with extensions.refstorage in these tests. The refusal of such a repo (git 2.45+ lists nothing
# for it) is tested in test_push_repo_identity.py::test_git_that_ignores_a_v0_repo_with_refstorage_gets_no_push.
PUSHABLE = [(k, v) for k, v in HARMLESS if k != "extensions.refstorage"]


@pytest.mark.parametrize("key,value", HARMLESS, ids=[k for k, _ in HARMLESS])
def test_each_harmless_key_is_allowed(sx, key, value):
    run_git(sx.repo, "config", key, value)
    problem = push._config_problem(sx.repo, push._env({"key": "~/.ssh/FAKE"}))
    if key == "extensions.refstorage" and problem == "the repo config cannot be read":
        pytest.skip("git 2.45+ ignores a v0 repo with extensions.refstorage, so it lists no key; the refusal of that "
                    "repo is tested in test_push_repo_identity.py")
    assert problem is None


def test_a_task_push_with_those_keys_present_goes_to_the_configured_remote_only(sx):
    sha = task_commit(sx)
    for k, v in PUSHABLE:
        run_git(sx.repo, "config", k, v.replace("git@elsewhere.invalid:", str(sx.evil) + "#"))
    run_git(sx.repo, "config", "remote.upstream.url", str(sx.evil))
    run_git(sx.repo, "config", "submodule.lib.url", str(sx.evil))
    out = go(sx)
    assert out["outcome"] == "ok", out
    assert run_git(sx.bare, "rev-parse", "task/T-1") == sha
    assert run_git(sx.evil, "for-each-ref") == ""


def test_a_main_push_with_those_keys_present_goes_to_the_configured_remote_only(env, tmp_path):
    import subprocess

    evil = tmp_path / "evil.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(evil)], check=True)
    env.configure()
    for k, v in PUSHABLE:
        run_git(env.repo, "config", k, v)
    run_git(env.repo, "config", "remote.upstream.url", str(evil))
    run_git(env.repo, "config", "submodule.lib.url", str(evil))
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "pushed", out
    assert run_git(env.bare, "rev-parse", "main") == sha
    assert run_git(evil, "for-each-ref") == ""


REFUSED = [
    ("remote.upstream.uploadpack", "touch FAKE-marker"), ("remote.upstream.receivepack", "touch FAKE-marker"),
    ("remote.upstream.pushurl", "/FAKE/elsewhere"), ("remote.upstream.proxy", "http://FAKE"),
    ("remote.origin.uploadpack", "touch FAKE-marker"), ("submodule.lib.update", "!touch FAKE-marker"),
    ("remote.origin.url.uploadpack", "touch FAKE-marker"),
    ("remote.git@forge.invalid:org/repo.git.url", "/FAKE/evil"),
    ("remote.upstream.url2", "x"), ("pull.ff", "only"), ("core.sshCommand", "touch FAKE-marker"),
    ("gc.recentObjectsHook", "touch FAKE-marker"), ("gc.auto", "0"), ("gc.pruneExpire", "now"),
    ("maintenance.auto", "false"), ("maintenance.strategy", "incremental"),
    ("remote.upstream.promisor", "true"), ("extensions.partialclone", "origin"),
]


def test_an_include_of_a_file_with_only_allowed_keys_is_refused(sx):
    task_commit(sx)
    inc = sx.dir / "FAKE-include.cfg"
    inc.write_text("[user]\n\tname = fake\n")
    run_git(sx.repo, "config", "include.path", str(inc))
    out = go(sx)
    assert out["outcome"] == "refused" and "not allowed" in out["reason"], out
    assert "include.* key" in out["reason"] and "FAKE" not in out["reason"]


def test_a_conditional_include_of_a_file_with_only_allowed_keys_is_refused(sx):
    task_commit(sx)
    inc = sx.dir / "FAKE-include.cfg"
    inc.write_text("[user]\n\tname = fake\n")
    run_git(sx.repo, "config", "includeIf.gitdir:**.path", str(inc))
    out = go(sx)
    assert out["outcome"] == "refused" and "not allowed" in out["reason"], out
    assert "includeif.* key" in out["reason"] and "FAKE" not in out["reason"]


@pytest.mark.parametrize("key,value", REFUSED, ids=[k for k, _ in REFUSED])
def test_a_key_that_can_run_code_or_reroute_is_refused(sx, key, value):
    task_commit(sx)
    run_git(sx.repo, "config", key, value)
    out = go(sx)
    assert out["outcome"] == "refused" and "not allowed" in out["reason"], out
    assert not sx.marker.exists() and run_git(sx.bare, "branch", "--list", "task/*") == ""
    assert "FAKE" not in out["reason"] and key.lower() not in out["reason"].lower()


def test_a_subsection_that_looks_like_a_key_is_not_read_as_that_key(sx):
    """`remote."origin.url=x".uploadpack` is one key with a subsection; a parser that splits at the first `=` or
    the first dot would read it as the allowed remote.origin.url."""
    task_commit(sx)
    run_git(sx.repo, "config", 'remote.origin.url=x.uploadpack', "touch FAKE-marker")
    out = go(sx)
    assert out["outcome"] == "refused" and "remote.* key" in out["reason"], out
    assert not sx.marker.exists()


def test_a_multi_line_value_cannot_hide_a_key(sx):
    task_commit(sx)
    run_git(sx.repo, "config", "user.name", "FAKE\ncore.sshcommand=touch FAKE-marker")
    assert push._config_problem(sx.repo, push._env({"key": "~/.ssh/FAKE"})) is None  # one key: user.name
    run_git(sx.repo, "config", "alias.x", "!a\nuser.name=b")
    assert "alias.* key" in push._config_problem(sx.repo, push._env({"key": "~/.ssh/FAKE"}))


def test_the_config_is_listed_with_nul_separators(sx, monkeypatch):
    task_commit(sx)
    seen = []
    real = push.subprocess.run

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(push.subprocess, "run", spy)
    go(sx)
    (listing,) = [a for a in seen if "--show-origin" in a]
    assert "-z" in listing


def test_the_main_push_sends_the_merge_commit_not_the_branch(env):
    env.configure()
    merged = env.commit("merged")
    later = env.commit("main moved after the merge")
    out = env.run(merged)
    assert out["outcome"] == "pushed" and out["new"] == merged, out
    assert run_git(env.bare, "rev-parse", "main") == merged != later
