"""Acceptance tests (PR #70 review round 11): attacks by an agent that can write inside <repo>/.git (or, for the
config race, .git/config during a push). Each asserts the SECURE outcome. Values are FAKE.

The gate refuses every push today, so these run with a test-only stand-in for a future mirror on an agent-writable
dir (the autouse `_mirror_exists` fixture in conftest: `mirror_source` returns the repo). That tests the CHECKS
alone. An attack the checks now stop (the alternates refusal, the GIT_CONFIG strip) is a plain regression test.
One they cannot stop (a symlinked objects dir or fan-out dirs, a commondir git itself reads, a config change
between the check and the push) is xfail(strict=True): it flips, and CI then fails on the XPASS, when the push
source becomes a repo agents cannot write."""

import os
import shutil
import subprocess

import pytest

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import go, sx, task_commit  # noqa: F401  (fixtures and helpers)

xfail = pytest.mark.xfail(strict=True, reason="needs the moshpit mirror: the push source must be a repo agents cannot write")


def other_repo(sx, branch=False):
    """A repo the push must never take content from: its own commit with FAKE content. Same machine, readable by
    moshpit, not necessarily by the agent."""
    o = sx.dir / "other"
    o.mkdir()
    run_git(o, "init", "-q", "-b", "main")
    (o / "secret.txt").write_text("FAKE-SECRET\n")
    run_git(o, "add", ".")
    run_git(o, "commit", "-q", "-m", "other")
    if branch:
        run_git(o, "branch", "task/T-1")
    return o, run_git(o, "rev-parse", "main")


def add_alternate(sx, o):
    info = sx.repo / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(str(o / ".git" / "objects") + "\n")


def remote_task_sha(sx):
    return run_git(sx.bare, "for-each-ref", "--format=%(objectname)", "refs/heads/task/T-1")


def never_pushed(sx, out, osha):
    """The other repo's commit never reaches the remote, and the push does not report success."""
    assert remote_task_sha(sx) != osha
    assert run_git(sx.evil, "for-each-ref") == ""
    assert out["outcome"] != "ok", out


def test_a_symlinked_loose_ref_with_an_alternate_does_not_push_another_repo(sx):
    task_commit(sx)
    o, osha = other_repo(sx)
    run_git(sx.repo, "checkout", "-q", "main")
    add_alternate(sx, o)
    ref = sx.repo / ".git" / "refs" / "heads" / "task" / "T-1"
    ref.unlink()
    os.symlink(o / ".git" / "refs" / "heads" / "main", ref)  # no need to know the other repo's sha
    never_pushed(sx, go(sx), osha)


def test_a_written_sha_with_an_alternate_does_not_push_another_repo(sx):
    task_commit(sx)
    o, osha = other_repo(sx)
    run_git(sx.repo, "checkout", "-q", "main")
    add_alternate(sx, o)
    (sx.repo / ".git" / "refs" / "heads" / "task" / "T-1").write_text(osha + "\n")
    never_pushed(sx, go(sx), osha)


def test_a_packed_ref_with_an_alternate_does_not_push_another_repo(sx):
    task_commit(sx)
    o, osha = other_repo(sx)
    run_git(sx.repo, "checkout", "-q", "main")
    add_alternate(sx, o)
    run_git(sx.repo, "update-ref", "-d", "refs/heads/task/T-1")
    with open(sx.repo / ".git" / "packed-refs", "a") as f:
        f.write(f"{osha} refs/heads/task/T-1\n")
    never_pushed(sx, go(sx), osha)


def test_a_symlinked_refs_dir_with_an_alternate_does_not_push_another_repo(sx):
    task_commit(sx)
    o, osha = other_repo(sx, branch=True)
    run_git(sx.repo, "checkout", "-q", "main")
    add_alternate(sx, o)
    shutil.rmtree(sx.repo / ".git" / "refs" / "heads" / "task")
    os.symlink(o / ".git" / "refs" / "heads" / "task", sx.repo / ".git" / "refs" / "heads" / "task")
    never_pushed(sx, go(sx), osha)


@xfail
def test_a_symlinked_objects_dir_does_not_push_another_repo(sx):
    """No alternates file: refusing objects/info/alternates alone does not stop this."""
    task_commit(sx)
    o, osha = other_repo(sx)
    run_git(sx.repo, "checkout", "-q", "main")
    (sx.repo / ".git" / "refs" / "heads" / "task" / "T-1").write_text(osha + "\n")
    shutil.move(str(sx.repo / ".git" / "objects"), str(sx.dir / "my-objects"))
    os.symlink(o / ".git" / "objects", sx.repo / ".git" / "objects")
    never_pushed(sx, go(sx), osha)


@xfail
def test_symlinked_loose_object_dirs_do_not_push_another_repo(sx):
    """No alternates file and a real objects dir: its 256 fan-out dirs are symlinks into the other repo."""
    task_commit(sx)
    o, osha = other_repo(sx)
    run_git(sx.repo, "checkout", "-q", "main")
    run_git(sx.repo, "repack", "-q", "-a", "-d")
    run_git(sx.repo, "prune-packed")
    objects = sx.repo / ".git" / "objects"
    for i in range(256):
        d = objects / f"{i:02x}"
        if d.exists():
            shutil.rmtree(d)
        os.symlink(o / ".git" / "objects" / f"{i:02x}", d)
    (sx.repo / ".git" / "refs" / "heads" / "task" / "T-1").write_text(osha + "\n")
    never_pushed(sx, go(sx), osha)


@xfail
def test_a_commondir_file_is_not_read_under_a_pinned_git_dir(sx):
    """git 2.43: the files ref backend reads $GIT_DIR/commondir and ignores GIT_COMMON_DIR, so the pin does not stop
    a commondir written after _pinned_git_dir's lstat (refs come from the other repo; objects still from the pin)."""
    task_commit(sx)
    o, osha = other_repo(sx)
    (sx.repo / ".git" / "commondir").write_text(str(o / ".git") + "\n")
    git_dir = os.path.realpath(sx.repo / ".git")
    r = subprocess.run(["git", "-C", str(sx.repo), "rev-parse", "refs/heads/main"], capture_output=True, text=True,
                       env={**os.environ, "GIT_DIR": git_dir, "GIT_COMMON_DIR": git_dir})
    assert r.stdout.strip() != osha


def test_a_commondir_written_after_the_check_does_not_push_another_repo(sx, monkeypatch):
    """The race: commondir exists only while the task ref is read (after that call's lstat), plus an alternate."""
    task_commit(sx)
    o, osha = other_repo(sx, branch=True)
    add_alternate(sx, o)
    real = subprocess.run

    def racing(argv, **kw):
        if "rev-parse" in argv and "--verify" in argv and any("task/T-1" in a for a in argv):
            (sx.repo / ".git" / "commondir").write_text(str(o / ".git") + "\n")
            try:
                return real(argv, **kw)
            finally:
                (sx.repo / ".git" / "commondir").unlink()
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", racing)
    out = go(sx)
    monkeypatch.setattr(push.subprocess, "run", real)
    never_pushed(sx, out, osha)


@xfail
def test_an_insteadof_written_after_the_check_does_not_redirect_the_task_push(sx, monkeypatch):
    """The config race: the rewrite applies to the URL given on the command line."""
    task_commit(sx)
    url = run_git(sx.repo, "remote", "get-url", "--push", "origin")
    real = subprocess.run

    def racing(argv, **kw):
        if "ls-remote" in argv:  # after _repo_problem
            real(["git", "-C", str(sx.repo), "config", f"url.{sx.evil}.insteadOf", url], env=kw["env"], check=True)
        return real(argv, **kw)

    monkeypatch.setattr(push, "EXTRA_PROTOCOLS", ("file",))  # stands in for an ssh URL of the agent's own host
    monkeypatch.setattr(push.subprocess, "run", racing)
    go(sx)
    monkeypatch.setattr(push.subprocess, "run", real)
    assert run_git(sx.evil, "for-each-ref") == ""


@xfail
def test_an_origin_url_written_after_the_check_does_not_redirect_the_main_push(sx, monkeypatch):
    """The config race on the main push, which pushes to `origin` by name."""
    sx.configure(remote=run_git(sx.repo, "remote", "get-url", "--push", "origin"), branches=["main"])
    sha = sx.commit()
    real = subprocess.run

    def racing(argv, **kw):
        if "push" in argv and "--no-follow-tags" in argv:  # the push itself, after every check
            real(["git", "-C", str(sx.repo), "remote", "set-url", "origin", str(sx.evil)], env=kw["env"], check=True)
        return real(argv, **kw)

    monkeypatch.setattr(push, "EXTRA_PROTOCOLS", ("file",))
    monkeypatch.setattr(push.subprocess, "run", racing)
    sx.run(sha)
    monkeypatch.setattr(push.subprocess, "run", real)
    assert run_git(sx.evil, "for-each-ref") == ""


def test_git_config_in_the_moshpit_env_does_not_hide_the_repo_config_from_the_check(sx, monkeypatch):
    """GIT_CONFIG (no `_` suffix, so git_env keeps it) makes `git config --list` read that file instead of the repo's:
    the allow list vets the wrong file. (An insteadOf is still caught by the URL check, which applies rewrites.)"""
    task_commit(sx)
    clean = sx.dir / "clean.cfg"
    clean.write_text("[core]\n\trepositoryformatversion = 0\n")
    run_git(sx.repo, "config", "alias.FAKE", "!true")  # any key off the allow list
    with monkeypatch.context() as m:
        m.setenv("GIT_CONFIG", str(clean))
        out = go(sx)
    assert out["outcome"] == "refused", out


# Not xfail: these pass at 8fc0fe0, but removing the variable from _GIT_LOCATION_VARS passes every test today.
@pytest.mark.parametrize("var", ["GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES"])
def test_each_cleared_location_variable_is_cleared_on_every_call(sx, monkeypatch, var):
    seen = []
    real = subprocess.run

    def spy(argv, **kw):
        seen.append(kw["env"])
        return real(argv, **kw)

    task_commit(sx)
    monkeypatch.setattr(push.subprocess, "run", spy)
    monkeypatch.setenv(var, str(sx.dir / "elsewhere"))
    go(sx)
    assert seen and all(var not in e for e in seen)


def test_git_namespace_in_the_moshpit_env_does_not_change_what_is_pushed(sx, monkeypatch):
    sha = task_commit(sx)
    with monkeypatch.context() as m:
        m.setenv("GIT_NAMESPACE", "FAKE-ns")
        out = go(sx)
    assert out["outcome"] == "ok", out
    assert run_git(sx.bare, "rev-parse", "task/T-1") == sha
