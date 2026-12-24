"""A git call of moshpit on the host downloads no LFS file: the env of every such call says so, and a checkout or a merge
leaves the pointer. The git-lfs here is a stand-in that reads the variable as git-lfs does."""

import os
import subprocess

import pytest

from moshpit import gitsafe
from moshpit.flow import gitio, merge_guard
from moshpit.integrations import forge, push
from moshpit.privacy import git_env
from tests.conftest import run_git

VAR = "GIT_LFS_SKIP_SMUDGE"


def mirror_modes(tmp_path):
    return [gitsafe.fixed_env(mode, tmp_path, tmp_path, common_dir=tmp_path if mode == "agent" else None,
                              ssh_command="ssh" if mode == "remote" else None) for mode in gitsafe.MODES]


def push_call(repo, monkeypatch):
    seen = {}
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: seen.update(k["env"]))
    push._git(repo, "status")
    return [seen]


@pytest.mark.parametrize("envs", [
    lambda repo, tmp, mp: [git_env(), git_env({VAR: "0"})],
    lambda repo, tmp, mp: [gitsafe.pinned(repo)[1]],
    lambda repo, tmp, mp: mirror_modes(tmp),
    lambda repo, tmp, mp: [push._env({})],
    lambda repo, tmp, mp: push_call(repo, mp),
    lambda repo, tmp, mp: [forge.tool_env(tool, "t", "h", "d") for tool in ("gh", "glab")],
], ids=["git_env", "pinned", "mirror modes", "push env", "push call", "forge tools"])
def test_every_env_of_a_host_git_call_downloads_no_lfs_file(repo, tmp_path, monkeypatch, envs):
    monkeypatch.setenv(VAR, "0")  # what moshpit inherited does not count
    assert {env.get(VAR) for env in envs(repo, tmp_path, monkeypatch)} == {"1"}


# It notes what it would fetch: a connection to the configured address, which some versions open before they read the
# variable, and a download, which the variable stops.
STAND_IN = """#!/bin/sh
[ "$1" = smudge ] && $GIT_SSH_COMMAND lfs.invalid
if [ "$1" = smudge ] && [ "$(git config lfs.url)" != file:///dev/null ]; then
    echo "connect $(git config lfs.url)" >> "{log}"
fi
if [ "$1" = smudge ] && [ "$GIT_LFS_SKIP_SMUDGE" != 1 ]; then
    echo "$2" >> "{log}"
    echo downloaded
else
    exec cat
fi
"""


def users_git_config(tmp_path, monkeypatch, *entries):
    """The person's own git config. In the project's own config moshpit refuses a filter like this and a merge driver."""
    home = tmp_path / "home"
    home.mkdir()
    for key, value in entries:
        subprocess.run(["git", "config", "--file", str(home / ".gitconfig"), key, value], check=True)
    monkeypatch.setenv("HOME", str(home))


# Not `lfs`: a machine with git-lfs has `filter.lfs.process` set, which would call the stand-in in another way.
FILTER = "standin"


def test_a_checkout_and_a_merge_leave_the_lfs_pointer(repo, tmp_path, monkeypatch):
    log, program = tmp_path / "downloads.log", tmp_path / "bin" / "git-lfs"
    program.parent.mkdir()
    program.write_text(STAND_IN.format(log=log))
    program.chmod(0o755)
    ssh = tmp_path / "ssh"  # the user's: what an address that the repo's config puts over ours would start
    ssh.write_text(f'#!/bin/sh\necho "ssh $@" >> "{log}"\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(VAR, "0")
    users_git_config(tmp_path, monkeypatch, ("lfs.url", "ssh://git@lfs.invalid/x.git"),
                     (f"filter.{FILTER}.clean", "git-lfs clean %f"), (f"filter.{FILTER}.smudge", "git-lfs smudge %f"),
                     (f"filter.{FILTER}.required", "true"))
    (repo / ".gitattributes").write_text(f"*.bin filter={FILTER} -text\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "lfs")
    pointer = "version https://git-lfs.github.com/spec/v1\n"
    run_git(repo, "switch", "-qc", "task/T-1")
    (repo / "b.bin").write_text(pointer)
    run_git(repo, "add", "b.bin")
    run_git(repo, "commit", "-qm", "pointer")
    sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-q", "main")
    scratch = tmp_path / "scratch"

    assert gitsafe.run(repo, "worktree", "add", "--detach", str(scratch), sha).returncode == 0
    (scratch / "b.bin").unlink()
    assert gitsafe.run(repo, "checkout", "--", "b.bin", cwd=scratch).returncode == 0
    merge = gitio.git(repo, "-c", "user.name=m", "-c", "user.email=m@localhost", "merge", "--no-ff", "-m", "m", sha,
                      check=False)
    assert merge.returncode == 0, merge.stderr
    assert not log.exists()
    assert (scratch / "b.bin").read_text() == pointer == (repo / "b.bin").read_text()
    # A later commit keeps the pointer as it is: it is not taken for a change.
    os.utime(repo / "b.bin", (0, 0))
    assert gitio.git(repo, "status", "--porcelain").stdout == ""
    (repo / "c.txt").write_text("c\n")
    assert gitio.commit_paths(repo, ["c.txt", "b.bin"], "c")
    assert run_git(repo, "show", "HEAD:b.bin") == pointer.strip()


def test_a_host_merge_runs_no_lfs_merge_driver(repo, tmp_path, monkeypatch):
    log, driver = tmp_path / "driver.log", tmp_path / "driver"
    driver.write_text(f'#!/bin/sh\necho ran >> "{log}"\n')  # it says success and keeps our side
    driver.chmod(0o755)
    users_git_config(tmp_path, monkeypatch, ("merge.lfs.driver", f"{driver} %O %A %B"))
    (repo / ".gitattributes").write_text("*.bin merge=lfs -text\n")
    (repo / "b.bin").write_text("oid base\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "base")
    run_git(repo, "switch", "-qc", "task/T-1")
    (repo / "b.bin").write_text("oid theirs\n")
    run_git(repo, "commit", "-qam", "theirs")
    sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-q", "main")
    (repo / "b.bin").write_text("oid ours\n")
    run_git(repo, "commit", "-qam", "ours")

    assert merge_guard.preview(repo, run_git(repo, "rev-parse", "HEAD"), sha).conflict
    merge = gitio.git(repo, "-c", "user.name=m", "-c", "user.email=m@localhost", "merge", "--no-ff", "-m", "m", sha,
                      check=False)
    assert merge.returncode != 0 and not log.exists()
    assert gitio.git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split() == ["b.bin"]
    assert "oid ours" in (repo / "b.bin").read_text() and "oid theirs" in (repo / "b.bin").read_text()


def test_a_binary_file_changed_on_both_sides_is_a_conflict(repo):
    (repo / ".gitattributes").write_text("*.bin merge=lfs -text\n")
    (repo / "b.bin").write_bytes(b"\0base")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "base")
    run_git(repo, "switch", "-qc", "task/T-1")
    (repo / "b.bin").write_bytes(b"\0theirs")
    run_git(repo, "commit", "-qam", "theirs")
    sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-q", "main")
    (repo / "b.bin").write_bytes(b"\0ours")
    run_git(repo, "commit", "-qam", "ours")

    assert merge_guard.preview(repo, run_git(repo, "rev-parse", "HEAD"), sha).conflict
    merge = gitio.git(repo, "-c", "user.name=m", "-c", "user.email=m@localhost", "merge", "--no-ff", "-m", "m", sha,
                      check=False)
    assert merge.returncode == 1 and (repo / "b.bin").read_bytes() == b"\0ours"
