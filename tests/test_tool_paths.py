"""The one list of tool paths for every sandbox: the active node with its npm, uv, uv's pythons and the browsers.
Real bubblewrap, a fake home with fake tools."""

import os
import shutil
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.test_sandbox_isolation import SECRET, World

real_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def tool(path: Path, says: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho {says}\n")
    path.chmod(0o755)
    return path


def node_install(prefix: Path) -> Path:
    """A node install as nvm lays it out: `bin/npm` is a link into `lib`. Gives its bin folder."""
    tool(prefix / "bin" / "node", "fake-node")
    tool(prefix / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js", "fake-npm")
    (prefix / "bin" / "npm").symlink_to("../lib/node_modules/npm/bin/npm-cli.js")
    (prefix / "etc").mkdir()
    (prefix / "etc" / "npmrc").write_text(SECRET)
    return prefix / "bin"


def on_path(monkeypatch, *dirs) -> None:
    monkeypatch.setenv("PATH", ":".join([*map(str, dirs), "/usr/bin", "/bin"]))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    return w


@real_bwrap
def test_a_project_command_runs_npm_of_the_active_node(world, monkeypatch):
    prefix = world.home / ".nvm" / "versions" / "node" / "v20.1.0"
    on_path(monkeypatch, node_install(prefix))
    r = world.run(f"node; npm; cat '{prefix}/etc/npmrc' 2>&1; true")
    assert r.stdout.split()[:2] == ["fake-node", "fake-npm"], r.output
    assert SECRET not in r.output, r.output


@real_bwrap
def test_a_project_command_runs_a_uv_that_is_a_link(world, monkeypatch):
    real = tool(world.home / "apps" / "uv-1" / "uv", "fake-uv")
    (real.parent / "other").write_text("not a tool")
    bindir = world.home / ".local" / "bin"
    bindir.mkdir(parents=True)
    (bindir / "uv").symlink_to(real)
    on_path(monkeypatch, bindir)
    r = world.run(f"uv; ls '{real.parent}'")
    assert r.stdout.split() == ["fake-uv", "uv"], r.output


@real_bwrap
def test_a_tool_inside_the_main_checkout_stays_hidden(world, monkeypatch):
    bindir = tool(world.repo / ".venv" / "bin" / "uv", "fake-uv").parent
    on_path(monkeypatch, bindir)
    r = world.run(f"ls -A '{world.repo}'")
    assert ".venv" not in r.stdout.split() and ".worktrees" in r.stdout.split(), r.output


def test_uv_and_uvx_are_listed_as_single_files(home, monkeypatch):
    bindir = home / ".local" / "bin"
    uv, uvx = tool(bindir / "uv", "x"), tool(bindir / "uvx", "x")
    tool(bindir / "deploy", "x")
    on_path(monkeypatch, bindir)
    listed = sandbox.toolchain_ro()
    assert {uv, uvx} <= set(listed)
    assert bindir not in listed and bindir / "deploy" not in listed


@pytest.mark.parametrize(("folder", "listed"), [
    (".nvm/versions/node/v20.1.0", True),
    (".asdf/installs/nodejs/20.1.0", True),
    (".local", False),       # node unpacked into a folder that holds other things
    ("", False),
    ("tools/v20-old", False),
])
def test_only_a_folder_of_one_node_version_is_listed(home, monkeypatch, folder, listed):
    prefix = home / folder
    on_path(monkeypatch, node_install(prefix))
    got = [p for p in sandbox.toolchain_ro() if p in (prefix, prefix / "bin", prefix / "lib")]
    assert got == ([prefix / "bin", prefix / "lib"] if listed else [])


def test_a_node_that_is_not_in_a_bin_folder_is_not_listed(home, monkeypatch):
    prefix = home / "node" / "v20.1.0"
    tool(prefix / "tools" / "node", "x")
    on_path(monkeypatch, prefix / "tools")
    assert not [p for p in sandbox.toolchain_ro() if p.is_relative_to(prefix)]


def test_the_active_node_is_followed_through_a_link(home, monkeypatch):
    prefix = home / ".nvm" / "versions" / "node" / "v20.1.0"
    node_install(prefix)
    (home / ".nvm" / "current").symlink_to(prefix)
    on_path(monkeypatch, home / ".nvm" / "current" / "bin")
    assert {prefix / "bin", prefix / "lib"} <= set(sandbox.toolchain_ro())


def test_a_relative_path_entry_lists_nothing(home, monkeypatch):
    tool(home / "here" / "uv", "x")
    monkeypatch.chdir(home)
    fixed = [home / ".local/share/uv/python", home / ".cache/ms-playwright"]
    monkeypatch.setenv("PATH", "here:")
    assert sandbox.toolchain_ro() == fixed


def test_the_system_tools_add_nothing_to_a_command(home, tmp_path, monkeypatch):
    """Tools in the system folders are bound with them, and the pythons and browsers of uv are always listed."""
    monkeypatch.setenv("PATH", os.defpath)
    listed = sandbox.toolchain_ro()
    assert listed[:2] == [home / ".local/share/uv/python", home / ".cache/ms-playwright"]
    assert all(p.is_relative_to("/usr") for p in listed[2:])
