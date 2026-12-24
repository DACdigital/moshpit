"""The checks on the agent-writable repo that stay under the gate: no objects/info/alternates (on every git call, like
commondir), and none of the git variables that move a repo, its config, its objects or its programs. They are not the
boundary (the mirror is); each one is still tested, so removing it fails a test."""

import subprocess

import pytest

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import contained, go, sx, task_commit  # noqa: F401  (fixtures and helpers)

MISMATCH = "git does not resolve the repo to its own git directory"

STRIPPED = ["GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
            "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_CONFIG",
            "GIT_EXEC_PATH", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_TRACE", "GIT_TRACE2",
            "GIT_TRACE_PACKET", "GIT_TRACE_CURL", "GIT_TRACE_SETUP", "GIT_TRACE_FOO"]


def write_alternates(repo, target="/nonexistent/objects"):
    info = repo / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(f"{target}\n")


def test_an_alternates_file_is_refused_by_the_task_push(sx):
    task_commit(sx)
    write_alternates(sx.repo)
    out = go(sx)
    contained(sx, out)
    assert out["reason"] == MISMATCH


def test_an_alternates_file_is_refused_by_the_main_push(sx):
    sx.configure(remote=run_git(sx.repo, "remote", "get-url", "--push", "origin"), branches=["main"])
    sha = sx.commit()
    write_alternates(sx.repo)
    out = sx.run(sha)
    assert out["outcome"] == "refused" and out["reason"] == MISMATCH
    assert run_git(sx.bare, "rev-parse", "main") != sha


def test_an_alternates_file_written_between_two_git_calls_is_refused_on_the_second(sx):
    assert push._git(sx.repo, "rev-parse", "HEAD").returncode == 0
    write_alternates(sx.repo)
    with pytest.raises(push.PushRefused):
        push._git(sx.repo, "rev-parse", "HEAD")


def test_an_empty_alternates_file_is_refused_too(sx):
    write_alternates(sx.repo, "")
    with pytest.raises(push.PushRefused):
        push._git(sx.repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("var", STRIPPED)
def test_each_variable_is_dropped_from_every_git_call_of_a_task_push(sx, monkeypatch, var):
    seen, real = [], subprocess.run

    def spy(argv, **kw):
        seen.append(kw["env"])
        return real(argv, **kw)

    task_commit(sx)
    monkeypatch.setattr(push.subprocess, "run", spy)
    monkeypatch.setenv(var, str(sx.dir / "elsewhere"))
    go(sx)
    assert seen and all(var not in e for e in seen)


@pytest.mark.parametrize("var", STRIPPED)
def test_each_variable_is_dropped_from_every_git_call_of_the_main_push(sx, monkeypatch, var):
    sx.configure(remote=run_git(sx.repo, "remote", "get-url", "--push", "origin"), branches=["main"])
    sha = sx.commit()
    seen, real = [], subprocess.run

    def spy(argv, **kw):
        seen.append(kw["env"])
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", spy)
    monkeypatch.setenv(var, str(sx.dir / "elsewhere"))
    sx.run(sha)
    assert seen and all(var not in e for e in seen)


@pytest.mark.parametrize("main", [False, True])
def test_the_callers_protocol_list_never_reaches_git(sx, monkeypatch, main):
    """moshpit names the protocols itself: none for a local call, ssh for a network call."""
    if main:
        sx.configure(remote=run_git(sx.repo, "remote", "get-url", "--push", "origin"), branches=["main"])
        sha = sx.commit()
    else:
        task_commit(sx)
    seen, real = [], subprocess.run

    def spy(argv, **kw):
        seen.append(("push" in argv or "ls-remote" in argv, kw["env"]["GIT_ALLOW_PROTOCOL"]))
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", spy)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext:fd")
    sx.run(sha) if main else go(sx)
    network = ":".join((*push.EXTRA_PROTOCOLS, "ssh"))
    assert (True, network) in seen
    assert all(value == (network if net else "") for net, value in seen)


def test_the_env_given_to_git_by_the_caller_is_stripped_too(sx, monkeypatch):
    seen, real = [], subprocess.run

    def spy(argv, **kw):
        seen.append(kw["env"])
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", spy)
    push._git(sx.repo, "rev-parse", "HEAD", env={"GIT_TRACE": "1", "GIT_CONFIG": "x", "PATH": "/usr/bin"})
    assert "GIT_TRACE" not in seen[0] and "GIT_CONFIG" not in seen[0] and seen[0]["PATH"] == "/usr/bin"
