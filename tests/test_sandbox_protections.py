"""Each protection of the sandbox on its own: take one away and one of these tests fails. Real bwrap, FAKE files only
(a fake home, a fake data dir, a fake push key); nothing real is read or written."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.test_sandbox_isolation import SECRET, World

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

# Spelled out here, not read from sandbox.HIDDEN_IN_HOME: a test that took its list from the code would lose an entry
# together with the entry.
HIDDEN_ENTRIES = [".ssh", ".config/gh", ".config/glab-cli"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    return w


def _write_integrations(w, key: Path):
    (w.data / "integrations.yaml").write_text(
        f"proj:\n  push:\n    remote: git@example.invalid:o/r.git\n    key: {key}\n")


def test_a_push_key_inside_the_worktree_is_masked(world):
    key = world.wt / "deploy" / "push.key"
    key.parent.mkdir()
    key.write_text(SECRET)
    _write_integrations(world, key)
    r = world.run(f"cat '{key}' 2>&1; ls -A '{key.parent}' 2>&1; true")
    assert SECRET not in r.output, r.output


def test_a_push_key_inside_a_tree_bound_read_write_is_masked(world, tmp_path):
    tools = tmp_path / "tools"
    (tools / "keys").mkdir(parents=True)
    key = tools / "keys" / "push.key"
    key.write_text(SECRET)
    (tools / "ok.txt").write_text("fine")
    _write_integrations(world, key)
    r = world.run(f"cat '{tools}/ok.txt'; cat '{key}' 2>&1; true", rw=[tools])
    assert "fine" in r.output and SECRET not in r.output, r.output


def test_a_push_key_inside_the_main_git_dir_is_masked(world):
    key = world.repo / ".git" / "deploy.key"
    key.write_text(SECRET)
    _write_integrations(world, key)
    r = world.run(f"git log -1 --format=%s; cat '{key}' 2>&1; true")
    assert "init" in r.output and SECRET not in r.output, r.output


@pytest.mark.parametrize("entry", HIDDEN_ENTRIES)
def test_each_hidden_home_entry_stays_hidden_from_a_path_dir(world, monkeypatch, entry):
    bindir = world.home / entry / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (bindir / "tool").write_text(SECRET)
    (world.home / entry / "secret").write_text(SECRET)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    r = world.run(f"echo \"$PATH\"; cat '{bindir}/tool' '{world.home}/{entry}/secret' 2>&1; true")
    assert SECRET not in r.output and str(bindir) not in r.stdout.splitlines()[0], r.output


@pytest.mark.parametrize("entry", HIDDEN_ENTRIES)
def test_each_hidden_home_entry_stays_hidden_from_a_bound_tree(world, entry):
    (world.home / entry).mkdir(parents=True, exist_ok=True)
    (world.home / entry / "secret").write_text(SECRET)
    r = world.run(f"cat '{world.home}/{entry}/secret' 2>&1; ls -A '{world.home}/{entry}' 2>&1; true",
                  ro=[world.home / entry])
    assert SECRET not in r.output, r.output


@pytest.mark.parametrize("sub", [".claude/bin", ".claude/plugins/x/bin", ".config/tools/bin", ".config"])
def test_a_path_dir_under_claude_or_config_is_not_bound(world, monkeypatch, sub):
    d = world.home / sub
    d.mkdir(parents=True, exist_ok=True)
    (d / "tool").write_text(SECRET)
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    r = world.run(f"echo \"$PATH\"; cat '{d}/tool' 2>&1; true")
    assert SECRET not in r.output and str(d) not in r.stdout.splitlines()[0], r.output


def test_a_path_dir_elsewhere_under_home_is_still_bound(world, monkeypatch):
    d = world.home / ".local" / "bin"
    d.mkdir(parents=True)
    (d / "tool").write_text("fine")
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    assert "fine" in world.run(f"cat '{d}/tool'").output


def _argv(w, inner=("/bin/true",)):
    fds: list[int] = []
    try:
        return sandbox.build_bwrap(list(inner), cwd=w.wt, kind="test", data_dir=w.data, fds=fds, repo=w.repo)
    finally:
        for fd in fds:
            os.close(fd)


def test_the_sandbox_is_its_own_session_and_has_no_controlling_terminal(world):
    """Without --new-session the command shares the session of bwrap's parent and could push input into its tty."""
    r = world.run('cut -d" " -f6 /proc/self/stat; cat /proc/self/stat | cut -d" " -f7')
    sid, tty = r.stdout.split()[:2]
    assert sid != "0" and tty == "0", r.output
    assert "--new-session" in _argv(world)


def test_caps_are_dropped_and_the_flag_is_there(world):
    a = _argv(world)
    assert "--cap-drop" in a and a[a.index("--cap-drop") + 1] == "ALL"
    r = world.run("grep -E 'CapEff|CapBnd|NoNewPrivs' /proc/self/status")
    assert "CapEff:\t0000000000000000" in r.output and "NoNewPrivs:\t1" in r.output, r.output
    if os.geteuid() != 0:  # real root (the CI container) runs bwrap without a user namespace: the bounding set stays
        assert "CapBnd:\t0000000000000000" in r.output, r.output


def test_clearenv_is_first_and_a_polluted_host_env_does_not_reach_the_command(world, monkeypatch):
    a = _argv(world)
    assert "--clearenv" in a and a.index("--clearenv") < a.index("--setenv")
    fds: list[int] = []
    argv = sandbox.build_bwrap(["/usr/bin/env"], cwd=world.wt, kind="test", data_dir=world.data, fds=fds,
                               repo=world.repo)
    polluted = {"PATH": os.environ["PATH"], "FAKE_LEAK": SECRET, "MOSHPIT_FORGE_TOKEN": SECRET, "GH_TOKEN": SECRET}
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=polluted, start_new_session=True,
                           pass_fds=fds)
    finally:
        for fd in fds:
            os.close(fd)
    assert SECRET not in r.stdout and "FAKE_LEAK" not in r.stdout, r.stdout
