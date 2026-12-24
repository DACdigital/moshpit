"""What a project's own git config, or a submodule's, may name: no filter or merge driver but git-lfs, and no include
of a file of the project. FAKE programs only: each one writes a marker file."""

import os
import shutil

import pytest

from moshpit import gitsafe
from moshpit.flow import gitio, plan
from moshpit.gates.errors import GateError
from tests.conftest import init_repo, run_git
from tests.test_git_starts_no_program import every_call, made, plain  # noqa: F401

LFS = {"filter.lfs.clean": "git-lfs clean -- %f", "filter.lfs.smudge": "git-lfs smudge -- %f",
       "filter.lfs.process": "git-lfs filter-process", "filter.other.smudge": "git-lfs smudge --skip -- %f",
       "filter.other.process": "git-lfs filter-process --skip"}


def refused(repo, key):
    with pytest.raises(GateError) as error:
        gitio.git(repo, "rev-parse", "HEAD")
    assert error.value.code == "GIT_CONFIG_REFUSED" and f"`{key}`" in error.value.message
    assert f"--unset-all {key}" in error.value.message


@pytest.mark.parametrize("key,value", [
    ("filter.x.clean", None), ("filter.x.smudge", None), ("filter.x.process", None), ("merge.x.driver", None),
    ("filter.lfs.clean", "git-lfs clean -- %f; true"), ("include.path", "../inc.cfg"), ("include.path", "{repo}/inc.cfg"),
    ("include.path", "worktrees/T-1/inc.cfg"), ("include.path", "{repo}/away/inc.cfg")])
def test_an_entry_of_the_own_config_is_refused(made, tmp_path, key, value):  # noqa: F811
    repo, marker, prog = made
    head = run_git(repo, "rev-parse", "HEAD")
    (repo / "away").symlink_to(tmp_path)  # a link among the project's files: it can be pointed elsewhere later
    run_git(repo, "config", key, (value or str(prog)).replace("{repo}", str(repo)))
    refused(repo, key)
    every_call(repo, head)
    assert not marker.exists()


@pytest.fixture
def lfs(tmp_path, monkeypatch):
    """A fake program named git-lfs on PATH, which writes a marker and passes its input on."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git-lfs").write_text(f"#!/bin/sh\necho \"$1\" >> '{tmp_path / 'lfs-ran'}'\ncat\n")
    (bin_dir / "git-lfs").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "lfs-ran"


def test_the_standard_git_lfs_commands_are_accepted(made, lfs):  # noqa: F811
    repo = made[0]
    for key, value in LFS.items():
        run_git(repo, "config", key, value)
    gitsafe.no_programs(repo)
    run_git(repo, "config", "--unset", "filter.lfs.process")  # the fake speaks no long-running protocol
    (repo / ".git" / "info" / "attributes").write_text("*.bin filter=lfs\n")
    (repo / "a.bin").write_text("data\n")
    assert gitio.commit_paths(repo, ["a.bin"], "add")
    assert "clean" in lfs.read_text()


def users_config(tmp_path, monkeypatch, text):
    """The user's own git config, found through HOME: moshpit's calls drop every GIT_CONFIG_* variable."""
    (tmp_path / "userhome").mkdir()
    (tmp_path / "userhome" / ".gitconfig").write_text(text)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)


def test_the_users_own_config_is_left_alone(made, tmp_path, monkeypatch):  # noqa: F811
    repo, _, prog = made
    users_config(tmp_path, monkeypatch, f'[filter "x"]\n\tclean = {prog}\n[merge "x"]\n\tdriver = {prog}\n')
    assert "global\tfilter.x.clean=" in gitio.git(repo, "config", "--list", "--show-scope").stdout


@pytest.fixture
def submodule(made, tmp_path):  # noqa: F811
    """(repo, marker, program): `made` with a checked-out submodule `sm`, whose attributes send every file through the
    filter `x`, a branch `other` with one more file, and settings that ask git to look into the submodule."""
    repo, marker, prog = made
    prog.write_text(f"#!/bin/sh\necho \"$0\" >> '{marker}'\ncat\n")
    source = init_repo(tmp_path / "source")
    run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sm")
    run_git(repo, "config", "-f", ".gitmodules", "submodule.sm.ignore", "none")
    run_git(repo, "config", "submodule.sm.ignore", "none")
    run_git(repo, "add", ".gitmodules")
    run_git(repo, "commit", "-q", "-m", "sm")
    run_git(repo, "checkout", "-q", "-b", "other")
    (repo / "new").write_text("n\n")
    run_git(repo, "add", "new")
    run_git(repo, "commit", "-q", "-m", "new")
    run_git(repo, "checkout", "-q", "main")
    (repo / ".git" / "modules" / "sm" / "info" / "attributes").write_text("* filter=x\n")
    return repo, marker, prog


CALLS = {
    "status": ("status", "--porcelain"),
    "diff": ("diff", "HEAD"),
    "add": ("add", "-A"),
    "commit": ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "x"),
    "merge": ("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m", "x", "other"),
    "checkout": ("checkout", "other"),
    "worktree add": ("worktree", "add", "-q", "--detach", "../wt", "main"),
}


def touch(repo):
    """A file of the submodule with a new time and the same size: git reads it again, through the filter."""
    when = int.from_bytes(os.urandom(3))
    os.utime(repo / "sm" / "README.md", (when, when))


@pytest.mark.parametrize("call", CALLS)
def test_a_submodule_with_a_filter_is_refused_on_each_call(submodule, call):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    touch(repo)
    plain(repo, "status")
    assert marker.exists()
    marker.unlink()
    touch(repo)
    with pytest.raises(GateError) as error:
        gitio.git(repo, *CALLS[call], check=False)
    assert "git -C sm config" in error.value.message
    assert not marker.exists()


@pytest.mark.parametrize("call", CALLS)
def test_an_fsmonitor_of_a_submodule_is_not_started(submodule, call):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "core.fsmonitor", str(prog))
    plain(repo / "sm", "status")
    assert marker.exists()
    marker.unlink()
    touch(repo)
    gitio.git(repo, *CALLS[call], check=False)
    assert not marker.exists()


@pytest.mark.parametrize("call", [("status", "--porcelain"), ("diff", "HEAD"), ("diff", "--name-only")])
def test_status_and_diff_do_not_walk_into_a_submodule(submodule, tmp_path, monkeypatch, call):
    repo, marker, prog = submodule
    users_config(tmp_path, monkeypatch, f'[filter "x"]\n\tclean = {prog}\n')  # the user's own: moshpit allows it
    touch(repo)
    plain(repo, *call)
    assert marker.exists()
    marker.unlink()
    touch(repo)
    gitio.git(repo, *call)
    gitio.git_bytes(repo, *call)
    assert not marker.exists()
    if call == ("diff", "HEAD"):
        assert plan.spec_diff(repo, "sm") is not None and not marker.exists()


def test_a_submodule_of_a_task_worktree_is_checked_too(submodule, tmp_path):
    repo, marker, prog = submodule
    work = repo / ".worktrees" / "T-1"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(work), "main")
    run_git(work, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    run_git(work / "sm", "config", "filter.x.clean", str(prog))
    with pytest.raises(GateError) as error:
        gitsafe.run(repo, "status", "--porcelain", cwd=work)
    assert error.value.code == "GIT_CONFIG_REFUSED" and not marker.exists()


def follows_elsewhere(repo, tmp_path):
    """Give the submodule's git folder a `commondir` that names a copy of it. Returns the copy's config file."""
    mine = repo / ".git" / "modules" / "sm"
    other = tmp_path / "copy"
    shutil.copytree(mine, other)
    run_git(repo, "config", "--file", str(other / "config"), "--unset", "core.worktree")
    run_git(repo, "config", "--file", str(other / "config"), "core.bare", "false")
    (mine / "commondir").write_text(f"{other}\n")
    return other / "config"


@pytest.mark.parametrize("call", ["add", "merge"])  # the calls that have no option to stay out of a submodule
def test_a_submodule_is_read_as_git_itself_reads_it(submodule, tmp_path, call):
    repo, marker, prog = submodule
    run_git(repo, "config", "--file", str(follows_elsewhere(repo, tmp_path)), "filter.x.clean", str(prog))
    touch(repo)
    plain(repo, "add", "-A")
    assert marker.exists()  # git's own call in the submodule follows the file
    marker.unlink()
    run_git(repo, "reset", "-q")
    touch(repo)
    with pytest.raises(GateError) as error:
        gitio.git(repo, *CALLS[call], check=False)
    assert error.value.code == "GIT_CONFIG_REFUSED" and not marker.exists()


def test_a_hook_of_a_submodule_is_found_where_git_reads_it(submodule, tmp_path):
    repo, _, prog = submodule
    other = str(follows_elsewhere(repo, tmp_path))
    run_git(repo, "config", "--file", other, "hook.fake.command", str(prog))
    run_git(repo, "config", "--file", other, "hook.fake.event", "post-index-change")
    assert "--config-env=hook.fake.enabled=MOSHPIT_OFF" in gitsafe.no_programs(repo)
