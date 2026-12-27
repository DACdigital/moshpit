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


@real_bwrap
@pytest.mark.parametrize(("config", "linked"), [(".config", False), (".claude", False), (".config", True)])
def test_a_tool_under_agent_or_tool_config_is_not_bound(world, monkeypatch, config, linked):
    if linked:  # as dotfile managers do
        (world.home / config).rename(world.home / "dotfiles")
        (world.home / config).symlink_to("dotfiles")
    prefix = world.home / config / "nvm" / "v20.1.0"
    tools = tool(world.home / config / "bin" / "uv", "fake-uv").parent
    tool(tools / "uvx", "fake-uvx")
    links = world.home / ".local" / "bin"  # an ordinary PATH folder with a link that leads into the config folder
    links.mkdir(parents=True)
    (links / "uvx").symlink_to(tools / "uvx")
    on_path(monkeypatch, node_install(prefix), links, tools)
    r = world.run(f"ls -d '{prefix.resolve()}'/* '{tools.resolve()}'/* 2>/dev/null; echo done")
    assert r.stdout.split() == ["done"], r.output


@real_bwrap
def test_a_tool_inside_the_data_dir_is_not_bound(world, monkeypatch):
    prefix = world.data / "v20.1.0"
    tools = tool(world.data / "bin" / "uv", "fake-uv").parent
    on_path(monkeypatch, node_install(prefix), tools)
    r = world.run(f"ls -d '{prefix}'/* '{tools}'/* 2>/dev/null; echo done")
    assert r.stdout.split() == ["done"], r.output


@real_bwrap
def test_a_project_command_uses_the_node_of_a_linked_path_entry(world, monkeypatch):
    prefix = world.home / ".nvm" / "versions" / "node" / "v20.1.0"
    node_install(prefix)
    (world.home / ".nvm" / "current").symlink_to(prefix)
    on_path(monkeypatch, world.home / ".nvm" / "current" / "bin")
    r = world.run("node; npm")
    assert r.stdout.split() == ["fake-node", "fake-npm"], r.output


@real_bwrap
def test_a_tool_folder_that_is_a_link_loop_stops_no_command(world):
    loop = world.home / ".local/share/uv/python"
    loop.parent.mkdir(parents=True)
    loop.symlink_to(loop.name)
    r = world.run("echo done")
    assert r.stdout.split() == ["done"], r.output


def test_a_node_lib_that_is_a_link_is_not_listed(home, monkeypatch):
    prefix = home / "nvm" / "v20.1.0"
    tool(prefix / "bin" / "node", "x")
    (home / "Documents").mkdir()
    (prefix / "lib").symlink_to(home / "Documents")
    on_path(monkeypatch, prefix / "bin")
    listed = sandbox.toolchain_ro()
    assert prefix / "bin" in listed and prefix / "lib" not in listed


def test_uv_and_uvx_are_listed_as_single_files(home, monkeypatch):
    bindir = home / ".local" / "bin"
    uv, uvx = tool(bindir / "uv", "x"), tool(bindir / "uvx", "x")
    tool(bindir / "deploy", "x")
    on_path(monkeypatch, bindir)
    listed = sandbox.toolchain_ro()
    assert {uv, uvx} <= set(listed)
    assert bindir not in listed and bindir / "deploy" not in listed


@pytest.mark.parametrize(("folder", "listed"), [
    (".nvm/versions/node/v20.1.0", "version"),
    (".asdf/installs/nodejs/20.1.0", "version"),
    ("tools/node-lts", "plain"),
    ("tools/v20.1-old", "plain"),
    ("work/2024", "plain"),  # a plain number is not a version
    (".local", "plain"),     # holds other things too: only node itself and its modules
    ("", "none"),            # the install folder would be the home
])
def test_what_of_a_node_install_is_listed(home, monkeypatch, folder, listed):
    prefix = home / folder
    on_path(monkeypatch, node_install(prefix))
    whole = [prefix, prefix / "bin", prefix / "bin" / "node", prefix / "lib", prefix / "lib" / "node_modules"]
    got = [p for p in sandbox.toolchain_ro() if p in whole]
    assert got == {"version": [prefix / "bin", prefix / "lib"],
                   "plain": [prefix / "bin" / "node", prefix / "lib" / "node_modules"], "none": []}[listed]


@pytest.mark.parametrize("linked", ["lib", "lib/node_modules"])
def test_a_plain_node_folder_with_a_linked_library_lists_nothing(home, monkeypatch, linked):
    prefix = home / "node"
    tool(prefix / "bin" / "node", "x")
    (home / "Documents" / "node_modules" / "npm").mkdir(parents=True)
    (home / "Documents" / "npm").mkdir()
    (prefix / linked).parent.mkdir(exist_ok=True)
    (prefix / linked).symlink_to(home / "Documents")
    on_path(monkeypatch, prefix / "bin")
    assert not [p for p in sandbox.toolchain_ro() if p.is_relative_to(prefix)]


@pytest.mark.parametrize("there", [None, "an earlier start", "an old link", "a link for the folder",
                                   "a file for the folder", "a folder others can open", "no modules open",
                                   "a place the run cannot read", "no place for the folder",
                                   "a folder for a link"])
def test_the_npm_links_of_a_run_are_made_in_a_folder_of_moshpit(home, tmp_path, there):
    node = str(tool(home / "node" / "bin" / "node", "x"))
    modules, root, elsewhere = str(home / "node" / "lib" / "node_modules"), tmp_path / "links", tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    if there == "no place for the folder":
        root = tmp_path / "missing" / "links"

    def start():
        listed = [node] if there == "no modules open" else [node, modules]
        deny = [str(tmp_path)] if there == "a place the run cannot read" else []
        path, opened = sandbox.run_path(str(home / "node" / "bin"), listed, deny, links=str(root))
        return path.split(":"), opened
    if there == "a link for the folder":
        root.symlink_to(elsewhere)
    elif there == "a file for the folder":
        root.write_text("x")
    elif there == "a folder others can open":
        root.mkdir()
        root.chmod(0o755)
    elif there == "a folder for a link":
        made = Path(start()[1][0])
        (made / "npm").unlink()
        (made / "npm").mkdir()
    elif there in ("an earlier start", "an old link"):
        made = Path(start()[1][0])
        if there == "an old link":
            (made / "npx").unlink()
            (made / "npx").symlink_to(elsewhere)
    path, opened = start()
    assert str(home / "node" / "bin") in path and not list(elsewhere.iterdir())
    if there not in (None, "an earlier start", "an old link"):
        assert not opened and len(path) == 2, path
        assert not list(root.rglob(".*"))  # no half-made link is left behind
        return
    made, = opened
    assert made in path and Path(made).parent == root and os.readlink(f"{made}/npx") == f"{modules}/npm/bin/npx-cli.js"
    assert sorted(os.listdir(made)) == ["npm", "npx"]


def test_a_node_in_a_plain_folder_without_npm_lists_nothing(home, monkeypatch):
    prefix = home / "scripts"
    tool(prefix / "bin" / "node", "x")
    (prefix / "lib" / "node_modules").mkdir(parents=True)
    on_path(monkeypatch, prefix / "bin")
    assert not [p for p in sandbox.toolchain_ro() if p.is_relative_to(prefix)]


@real_bwrap
def test_a_project_command_runs_npm_of_a_node_in_a_plain_folder(world, monkeypatch):
    prefix = world.home / "tools" / "node-lts"
    node_install(prefix)
    tool(prefix / "lib" / "other", SECRET)
    bindir = world.home / ".local" / "bin"  # the usual links: the install folder itself is not on the PATH
    bindir.mkdir(parents=True)
    (bindir / "node").symlink_to(prefix / "bin" / "node")
    (bindir / "npm").symlink_to(prefix / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js")
    on_path(monkeypatch, bindir)
    r = world.run(f"node; npm; cat '{prefix}/etc/npmrc' '{prefix}/lib/other' 2>&1; true")
    assert r.stdout.split()[:2] == ["fake-node", "fake-npm"] and SECRET not in r.output, r.output


def test_a_node_that_is_not_in_a_bin_folder_is_not_listed(home, monkeypatch):
    prefix = home / "node" / "v20.1.0"
    tool(prefix / "tools" / "node", "x")
    on_path(monkeypatch, prefix / "tools")
    assert not [p for p in sandbox.toolchain_ro() if p.is_relative_to(prefix)]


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
