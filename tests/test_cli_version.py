"""No run starts on a claude CLI that is too old to keep text in a prompt as text. The CLI here is a fake script that
prints a version, started through moshpit's own wrapper."""

import asyncio
from pathlib import Path

import claude_agent_sdk
import pytest

from moshpit.privacy import short_reason
from moshpit.workers import claude
from moshpit.workers.base import RunSpec, SessionRef
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.run_env import Env
from tests.test_runs import run
from tests.waiting import until

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Make `script` (the body of a shell script) the CLI that moshpit finds."""
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")

    def install(script: str) -> str:
        path = tmp_path / "fake-claude"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        monkeypatch.setattr(claude, "resolve_cli", lambda: str(path))  # as tests/conftest.py does
        return str(path)
    return install


def printing(text: str) -> str:
    return f"printf '%s\\n' '{text}'"


def start(tmp_path, adapter: ClaudeAdapter, resume: bool = False) -> None:
    spec = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="", system_append="", model="haiku",
                   mode="build")

    async def go():
        handle = await (adapter.resume(SessionRef("s-1", spec.workdir), spec) if resume else adapter.start(spec))
        await adapter.stop(handle)
    asyncio.run(go())


@pytest.mark.parametrize("version", ["2.1.248", "2.1.337", "2.2.0", "3.0.0", "10.0.0"])
def test_a_new_enough_cli_starts(tmp_path, cli, version):
    cli(printing(f"{version} (Claude Code)"))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert len(sdk.clients) == 1


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("version", ["2.1.247", "2.0.999", "1.9.999", "0.0.1"])
def test_an_old_cli_is_refused_and_the_message_says_what_to_do(tmp_path, cli, version, resume):
    cli(printing(f"{version} (Claude Code)"))
    sdk = FakeSDK()
    with pytest.raises(RuntimeError) as refused:
        start(tmp_path, ClaudeAdapter(sdk), resume)
    assert not sdk.clients
    said = short_reason(f"{type(refused.value).__name__}: {refused.value}")  # as a run records it
    assert str(refused.value) in said, "cut or scrubbed"
    assert "2.1.248 or later" in said and version in said and "`uv sync`" in said and "`claude update`" in said


@pytest.mark.parametrize("script", [
    "true",
    printing("Claude Code"),
    printing("v2.1.337"),
    printing("2.1 (Claude Code)"),
    printing("2.1.337-next (Claude Code)"),
    printing("9" * 5000 + ".0.0"),
    "printf '\\377\\n'",
    f"printf '%0100000d' 0; {printing('2.1.337')}",  # a first line without an end
    printing("2.1.337 (Claude Code)") + "; exit 1",
    "exec /FAKE/not/there",
], ids=["silent", "no number", "prefix", "two parts", "suffix", "huge number", "not text", "endless line", "failed",
        "cannot run"])
def test_a_cli_whose_version_cannot_be_read_is_refused(tmp_path, cli, script):
    cli(script)
    sdk = FakeSDK()
    with pytest.raises(RuntimeError, match=r"2\.1\.248 or later.*cannot be read"):
        start(tmp_path, ClaudeAdapter(sdk))
    assert not sdk.clients


def test_a_cli_that_does_not_answer_is_refused_and_ended(tmp_path, cli):
    child = tmp_path / "child.pid"
    # A child of its own, away from stdout, so only ending the whole group ends it. A good version comes, but too late.
    cli(f"sleep 30 >/dev/null 2>&1 & echo $! > '{child}'; wait; {printing('2.1.337')}")
    adapter = ClaudeAdapter(FakeSDK())
    adapter.version_timeout_s = 5  # room for a loaded machine to start the script before the limit
    with pytest.raises(RuntimeError, match="cannot be read"):
        start(tmp_path, adapter)
    pid = int(child.read_text())  # no file: the script never got as far as its child, and nothing was tested

    def ended() -> bool:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):  # gone before the open, or between the open and the read
            return True
        return state == "Z"

    until(ended, "the child of the CLI is ended with it", 5)


def test_the_version_is_read_again_at_every_start(tmp_path, cli):
    adapter = ClaudeAdapter(FakeSDK())
    cli(printing("2.1.337 (Claude Code)"))
    start(tmp_path, adapter)
    cli(printing("2.1.100 (Claude Code)"))  # the same path: replaced while moshpit runs
    with pytest.raises(RuntimeError, match="2.1.100"):
        start(tmp_path, adapter)


def test_the_bundled_cli_is_new_enough(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(BUNDLED_CLI))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert sdk.clients


def test_a_run_on_an_old_cli_fails_and_says_why(env, cli):
    cli(printing("2.1.100 (Claude Code)"))
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.run("A-05.1")["status"] == "failed" and not env.sdk.clients
    said = " ".join(e["message"] for e in env.events("A-05.1", "error"))
    assert "2.1.248 or later" in said and "2.1.100" in said and "`claude update`" in said
