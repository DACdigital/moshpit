"""One list of private home files holds for an agent run (Bash and the read tools) and for project commands.
FAKE files in a fake home only; nothing real is read, listed or written."""

import asyncio
import json
import shutil
import sqlite3

import pytest
from claude_agent_sdk import PermissionResultDeny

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
FILES = [".claude.json", ".netrc", ".git-credentials", ".docker/config.json", ".npmrc", ".pypirc"]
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


@needs_bwrap
@pytest.mark.parametrize("entry", ENTRIES)
def test_a_project_command_does_not_see_a_private_home_file_by_default(world, entry):
    r = world.run(f"cat '{world.home / entry / ENTRIES[entry]}' 2>&1; echo ran")
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"
