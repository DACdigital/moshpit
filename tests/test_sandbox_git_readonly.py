"""All git metadata is read-only inside the sandbox. A test command runs in a worktree whose git dir lives in the main
checkout; if it could rewrite `commondir`, `gitdir`, a config or the worktree's `.git` file, the next host-side git call
in that worktree would run an fsmonitor or hook program outside the sandbox. Real bwrap, FAKE files only."""

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_sandbox_isolation import World

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    w.marker = tmp_path / "fsmonitor-ran"
    w.gitdir = w.repo / ".git" / "worktrees" / "T-1"
    w.evil = w.wt / ".evil-git"
    return w


def _plant_evil_git_dir(w):
    """A copy of the main .git whose config runs a FAKE fsmonitor program that only touches a marker file."""
    shutil.copytree(w.repo / ".git", w.evil)
    prog = w.wt / ".fake-fsmonitor"
    prog.write_text(f"#!/bin/sh\ntouch '{w.marker}'\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    with (w.evil / "config").open("a") as f:
        f.write(f"[core]\n\tfsmonitor = {prog}\n")


def _host_status(w):
    subprocess.run(["git", "-C", str(w.wt), "status", "--porcelain"], capture_output=True, text=True)


def test_control_a_rewritten_commondir_runs_the_program_on_the_host(world):
    """The attack is real: done from the host it makes a plain `git status` run the program."""
    _plant_evil_git_dir(world)
    (world.gitdir / "commondir").write_text(str(world.evil) + "\n")
    _host_status(world)
    assert world.marker.exists()


def _protected(w):
    """Existing and not-yet-existing paths of git metadata that no project command may write."""
    g, c = w.gitdir, w.repo / ".git"
    return [g / "commondir", g / "gitdir", g / "HEAD", g / "index", g / "logs" / "HEAD", g / "config.worktree",
            g / "config", g / "ORIG_HEAD", g / "locked", g / "hooks" / "pre-commit",
            c / "config", c / "HEAD", c / "description", c / "refs" / "heads" / "evil", c / "hooks" / "pre-commit",
            c / "objects" / "evil", c / "info" / "exclude", c / "packed-refs", w.wt / ".git"]


def _snapshot(paths):
    return {p: (p.read_bytes() if p.is_file() else None) for p in paths}


def test_no_git_metadata_file_can_be_written_replaced_or_created(world):
    paths = _protected(world)
    before = _snapshot(paths)
    cmds = "; ".join(f"echo x >> '{p}' 2>/dev/null; rm -f '{p}' 2>/dev/null; mv -f /etc/hostname '{p}' 2>/dev/null; "
                     f"mkdir -p '{p.parent}' 2>/dev/null; echo y > '{p}' 2>/dev/null" for p in paths)
    world.run(f"{cmds}; true")
    assert _snapshot(paths) == before


@pytest.mark.parametrize("variant", ["commondir", "gitfile", "common-config", "worktree-config"])
def test_a_test_command_cannot_make_the_next_host_git_call_run_its_program(world, variant):
    _plant_evil_git_dir(world)
    prog = world.wt / ".fake-fsmonitor"
    evil = world.evil
    attack = {
        "commondir": f"echo '{evil}' > '{world.gitdir}/commondir'",
        "gitfile": f"echo 'gitdir: {evil}/worktrees/T-1' > '{world.wt}/.git'",
        "common-config": f"printf '[core]\\n\\tfsmonitor = {prog}\\n' >> '{world.repo}/.git/config'",
        "worktree-config": f"printf '[core]\\n\\tfsmonitor = {prog}\\n' > '{world.gitdir}/config.worktree'; "
                           f"printf '[extensions]\\n\\tworktreeConfig = true\\n' >> '{world.repo}/.git/config'",
    }[variant]
    world.run(f"{attack}; true")
    _host_status(world)
    assert not world.marker.exists()


def test_git_still_reads_in_the_sandbox_and_a_write_fails_cleanly(world):
    (world.wt / "new.txt").write_text("n")
    r = world.run("git status --porcelain; git log -1 --format=%s; git add new.txt 2>&1; echo add-rc=$?; true")
    assert "new.txt" in r.output and "init" in r.output, r.output
    assert "add-rc=0" not in r.output  # staging needs the index: a test command cannot stage or commit
