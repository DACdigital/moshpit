"""One list of private home files holds for an agent run (Bash and the read tools) and for project commands.
FAKE files in a fake home only; nothing real is read, listed or written."""

import asyncio
import json
import shutil
import sqlite3

import pytest
from claude_agent_sdk import PermissionResultDeny

from moshpit import sandbox
from moshpit.runs.manager import deny_read
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.test_claude_adapter import collect, spec
from tests.test_sandbox_isolation import SECRET, World

needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

# Spelled out, not read from the code: a list taken from the code would lose an entry with the entry.
# entry -> the file in it that holds the fake secret ("" when the entry is that file)
DIRS = {".ssh": "id_x", ".config/gh": "hosts.yml", ".config/glab-cli": "config.yml", ".aws": "credentials",
        ".config/gcloud": "credentials.db", ".azure": "msal_token_cache.json", ".kube": "config",
        ".gnupg": "private-keys-v1.d/x.key"}
FILES = [".claude.json", ".netrc", ".git-credentials", ".config/git/credentials",".docker/config.json", ".npmrc", ".pypirc"]
ENTRIES = {**DIRS, **dict.fromkeys(FILES, "")}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    for name in ("MOSHPIT_DENY_READ", "CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    for entry, inner in ENTRIES.items():
        _fill(w.home / entry / inner)
    return w


def _fill(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRET)


def _deny(w):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE project (id TEXT, repo_path TEXT)")
    conn.execute("CREATE TABLE user (claude_config_dir TEXT)")
    try:
        return deny_read(conn, {"id": "p", "repo_path": str(w.repo)}, w.data)
    finally:
        conn.close()


def _agent(w, calls):
    """The options an agent run starts with, and the answer to each (tool, input) of `calls`: from the PreToolUse
    hook for Bash, from the permission callback for the read tools."""
    sdk, out = FakeSDK(), []
    adapter = ClaudeAdapter(sdk)

    async def go():
        h = await adapter.start(spec(w.wt, allowed_tools=["Read", "Grep", "Glob", "Bash(cat*)"], deny_read=_deny(w)))
        await collect(adapter, h)
        client = sdk.clients[0]
        hook = client.options.hooks["PreToolUse"][0].hooks[0]
        for tool, tool_input in calls:
            if tool == "Bash":
                r = await hook({"tool_name": tool, "tool_input": tool_input}, "t1", None)
                out.append(r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
            else:
                out.append(isinstance(await client.call_tool_gate(tool, tool_input), PermissionResultDeny))
        await adapter.stop(h)
        return client.options

    return asyncio.run(go()), out


@pytest.mark.parametrize("entry", ENTRIES)
def test_agent_bash_is_refused_each_private_home_file(world, entry):
    path = world.home / entry / ENTRIES[entry]
    rel = path.relative_to(world.home)
    commands = [f"cat {path}", f"cat ~/{rel}", f"cat $HOME/{rel}"]
    options, refused = _agent(world, [("Bash", {"command": c}) for c in commands])
    assert refused == [True] * len(commands)
    rule = f"Read(/{world.home / entry}/**)" if entry in DIRS else f"Read(/{world.home / entry})"
    assert rule in json.loads(options.settings)["permissions"]["deny"]  # what the CLI sandbox holds Bash to


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_read_tools_are_refused_each_private_home_file(world, entry):
    path = str(world.home / entry / ENTRIES[entry])
    _, refused = _agent(world, [("Read", {"file_path": path}), ("Grep", {"pattern": "FAKE", "path": path})])
    assert refused == [True, True]


@needs_bwrap
@pytest.mark.parametrize("entry", ENTRIES)
def test_a_project_command_does_not_see_a_private_home_file_that_is_bound(world, entry):
    r = world.run(f"cat '{world.home / entry / ENTRIES[entry]}' 2>&1; echo ran", ro=[world.home / entry])
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"


# (env name, its value under the tmp dir, the private file, what a project command binds to reach it)
MOVED = [("XDG_CONFIG_HOME", "xdg", "xdg/gh/hosts.yml", "xdg/gh"),
         ("XDG_CONFIG_HOME", "xdg", "xdg/glab-cli/config.yml", "xdg/glab-cli"),
         ("XDG_CONFIG_HOME", "xdg", "xdg/gcloud/credentials.db", "xdg/gcloud"),
         ("XDG_CONFIG_HOME", "xdg", "xdg/git/credentials", "xdg/git/credentials"),
         ("GH_CONFIG_DIR", "ghcfg", "ghcfg/hosts.yml", "ghcfg"),
         ("GH_CONFIG_DIR", "ghcfg", "ghcfg/other.yml", "ghcfg"),
         ("GH_CONFIG_DIR", "home", "home/hosts.yml", "home/hosts.yml"),  # HOME itself: only the two gh files
         ("GH_CONFIG_DIR", "home", "home/config.yml", "home/config.yml"),
         ("GH_CONFIG_DIR", "", "hosts.yml", "hosts.yml"),                # a parent of HOME
         ("GH_CONFIG_DIR", "home-link", "home/hosts.yml", "home/hosts.yml")]


@needs_bwrap
@pytest.mark.parametrize("name,value,file,bound", MOVED)
def test_a_config_dir_moved_by_the_env_is_private_too(world, tmp_path, monkeypatch, name, value, file, bound):
    (tmp_path / "home-link").symlink_to(world.home)
    _fill(tmp_path / file)
    monkeypatch.setenv(name, str(tmp_path / value))
    _, refused = _agent(world, [("Bash", {"command": f"cat {tmp_path / file}"}),
                                ("Bash", {"command": f"cat {world.gh}"}),  # the default place stays private
                                ("Bash", {"command": "cat README.md"})])
    assert refused == [True, True, False]
    r = world.run(f"cat '{tmp_path / file}' 2>&1; echo ran", ro=[tmp_path / bound])
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"


@needs_bwrap
@pytest.mark.parametrize("name", ["XDG_CONFIG_HOME", "GH_CONFIG_DIR"])
@pytest.mark.parametrize("value", ["", "gh", "."])
def test_an_empty_or_relative_config_dir_hides_nothing_of_the_project(world, monkeypatch, name, value):
    monkeypatch.chdir(world.wt)
    _fill(world.wt / "gh" / "hosts.yml")
    monkeypatch.setenv(name, value)
    _, refused = _agent(world, [("Bash", {"command": "cat gh/hosts.yml"})])
    assert refused == [False]
    assert SECRET in world.run("cat gh/hosts.yml").output


@needs_bwrap
@pytest.mark.parametrize("entry", [".aws", ".npmrc"])
def test_the_name_and_the_target_of_a_linked_entry_are_private(world, tmp_path, entry):
    target = tmp_path / "dotfiles" / "elsewhere"
    target.parent.mkdir()
    (world.home / entry).rename(target)
    (world.home / entry).symlink_to(target)
    file = target / ENTRIES[entry]
    options, refused = _agent(world, [("Bash", {"command": f"cat {file}"})])
    assert refused == [True]
    rules = json.loads(options.settings)["permissions"]["deny"]
    for path in (world.home / entry, target):
        assert (f"Read(/{path}/**)" if entry in DIRS else f"Read(/{path})") in rules
    r = world.run(f"cat '{file}' 2>&1; echo ran", rw=[target.parent])
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"


@pytest.mark.parametrize("entry", [".npmrc", ".ssh", ".claude/history.jsonl"])
@pytest.mark.parametrize("hops", [1, 2])
def test_an_entry_linked_to_dev_null_does_not_close_dev_null(world, tmp_path, entry, hops):
    """A link to /dev/null switches a config file off. It holds nothing, and commands need /dev/null."""
    path, target = world.home / entry, "/dev/null"
    if path.is_dir():
        shutil.rmtree(path)
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    if hops == 2:
        (tmp_path / "off").symlink_to(target)
        target = tmp_path / "off"
    path.symlink_to(target)
    _, refused = _agent(world, [("Bash", {"command": "cat README.md 2>/dev/null"}),
                                ("Bash", {"command": f"cat {world.home}/.aws/credentials 2>/dev/null"})])
    assert refused == [False, True]


@needs_bwrap
@pytest.mark.parametrize("entry", [".npmrc", ".ssh", ".claude/history.jsonl"])
def test_an_entry_that_is_a_link_loop_does_not_stop_a_project_command(world, entry):
    path = world.home / entry
    if path.is_dir():
        shutil.rmtree(path)
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    path.symlink_to(path)
    r = world.run(f"echo ran; cat '{world.home}/.aws/credentials' 2>&1; true", ro=[world.home / ".aws"])
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"
    assert path in sandbox.secret_paths(world.data)


@needs_bwrap
@pytest.mark.parametrize("entry", ENTRIES)
def test_a_project_command_does_not_see_a_private_home_file_by_default(world, entry):
    r = world.run(f"cat '{world.home / entry / ENTRIES[entry]}' 2>&1; echo ran")
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"
