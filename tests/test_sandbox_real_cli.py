"""A run never executes commands outside the sandbox. Real CLI, real bubblewrap and socat, a fake model: these tests
fail, and do not skip, on a machine without the sandbox tools."""

import asyncio
import dataclasses
import os
import tempfile
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeSDKClient, PermissionResultAllow

from moshpit.workers import claude
from moshpit.workers.base import Decision, RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, extra_path, resolve_cli, stage_wrapper
from tests import fake_model
from tests.conftest import init_repo

IN_SANDBOX = "grep -c '^Seccomp:.2' /proc/self/status >> ran"


@pytest.fixture(autouse=True)
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


@pytest.fixture
def disk():
    """The folder of one run, outside /dev. The temp folder of a test run is usually in /dev/shm, and the CLI's sandbox
    gives no write access below /dev/ and mounts its own /dev there."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        yield Path(folder)


def drive(folder, commands, path_front=None, client=None, main_checkout=False, api_key="fake-key", keys=None,
          mode="build"):
    """One run of the real CLI in `folder/work`: the events it gave, what the commands wrote, and the whole tool
    results for a failure message."""
    work, config = folder / "work", folder / "config"
    work.mkdir(exist_ok=True)
    config.mkdir(exist_ok=True)
    stage_wrapper(folder / "data")

    async def go(url, short):
        env = {"ANTHROPIC_BASE_URL": url, "TMPDIR": short,
               "CLAUDE_CODE_TMPDIR": short, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        # None: a run without a product key, as on a local endpoint.
        env |= {"ANTHROPIC_API_KEY": api_key} if api_key else {"ANTHROPIC_AUTH_TOKEN": "fake-token"}
        if path_front:
            env["PATH"] = os.pathsep.join(p for p in (str(path_front), extra_path(), os.environ["PATH"]) if p)
        # The suite refuses the default SDK client because a session costs money and needs a seat; this one has neither.
        adapter = ClaudeAdapter(client or (lambda options: ClaudeSDKClient(options)))
        handle = await adapter.start(RunSpec(
            run_id="r", agent_id="a", workdir=str(work), system_append="", model="haiku", mode=mode, prompt="go",
            allowed_tools=["Bash"], seat=Seat("test", str(config)), env=env, main_checkout=main_checkout))
        seen = []
        async with asyncio.timeout(90):
            async for event in adapter.events(handle):
                seen.append(event)
                if event.kind == "permission_request":
                    await adapter.answer(handle, event.data["request_id"], Decision(True))
                if event.kind == "turn_end":
                    await adapter.stop(handle)
        return seen

    results: list = []
    with fake_model.serve(commands, results, keys=keys) as url, tempfile.TemporaryDirectory(dir="/tmp") as short:
        events = asyncio.run(go(url, short))
    ran = work / "ran"
    return events, ran.read_text().split() if ran.exists() else [], results


def test_bash_runs_inside_the_sandbox(disk):
    events, ran, full = drive(disk, [IN_SANDBOX, IN_SANDBOX])
    assert ran == ["1", "1"], full


def test_no_command_runs_and_the_run_stops_when_the_sandbox_does_not_start(disk):
    broken = disk / "bin"
    broken.mkdir()
    (broken / "socat").write_text("#!/bin/sh\nexit 1\n")
    (broken / "socat").chmod(0o755)

    events, ran, full = drive(disk, [IN_SANDBOX, IN_SANDBOX], path_front=broken)

    assert ran == [], full
    results = [e.data for e in events if e.kind == "tool_result"]
    assert [r["ok"] for r in results] == [False]
    # The CLI itself holds the rule, also before moshpit has stopped the run.
    assert results[0]["summary"].startswith("Sandbox is required"), results
    errors = [e.data for e in events if e.kind == "error"]
    assert len(errors) == 1 and "sandbox did not start" in errors[0]["message"], errors
    assert events[-1].kind == "finished" and events[-1].data["exit_reason"] == "crashed"


@pytest.mark.parametrize("text", ["Exit code 1\nSandbox is required but failed to initialize: x", "no such file"])
def test_the_output_of_a_failed_command_stops_no_run(disk, text):
    command = "printf '%s\\n' " + " ".join(f"'{line}'" for line in text.split("\n")[1:] or [text]) + "; exit 1"
    succeeds = command.removesuffix("; exit 1")  # the same words from a command that did not fail
    events, ran, full = drive(disk, [command, succeeds, IN_SANDBOX])
    assert ran == ["1"] and not [e for e in events if e.kind == "error"], full


def _every_command_allowed(options):
    """A client whose command check lets every command through, so only the sandbox is left to hold the run."""
    async def allow(_tool, _input, _ctx):
        return PermissionResultAllow()

    return ClaudeSDKClient(dataclasses.replace(options, can_use_tool=allow))


def _files(top):
    return {str(p.relative_to(top)): p.read_bytes() if p.is_file() else None for p in top.rglob("*")}


@pytest.mark.parametrize("main_checkout", [True, False])
def test_a_main_checkout_run_cannot_write_git_or_moshpit_and_still_reads_the_log(disk, main_checkout):
    """The run of a task is the control: the same commands change the folder there."""
    work = init_repo(disk / "work")
    (work / ".moshpit").mkdir()
    (work / ".moshpit" / "project.yaml").write_text("name: x\n")
    before, own = _files(work / ".git"), _files(work / ".moshpit")
    commands = ["git log -1 --format=%s > log", "cat .moshpit/project.yaml > read", "git status --porcelain > status", "echo x > new && git add new",
                "git -c user.name=t -c user.email=t@example.invalid commit -q -m x", "git update-ref refs/heads/other HEAD", "echo x >> .git/info/exclude",
                "touch .git/made", "mv .git moved", "echo x >> .moshpit/project.yaml",
                "touch .moshpit/made", "mv .moshpit moved-too", IN_SANDBOX]

    _, ran, full = drive(disk, commands, client=_every_command_allowed, main_checkout=main_checkout)

    assert ran == ["1"], full
    assert (work / "log").read_text() == "init\n" and (work / "read").read_text().startswith("name: x"), full
    assert "?? .moshpit/" in (work / "status").read_text(), full
    now = _files(work / ".git")
    # The CLI itself leaves empty stand-ins on paths it protects, so a new empty entry says nothing.
    written = [k for k, v in before.items() if now.get(k) != v] + [k for k, v in now.items() if k not in before and v]
    written += ["made"] if "made" in now else []
    assert (written == []) is main_checkout, (written, full)
    assert ((work / ".moshpit").is_dir() and _files(work / ".moshpit") == own) is main_checkout, full
