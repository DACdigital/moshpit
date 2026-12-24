"""No run starts in API key mode unless the CLI says it uses the project's key: a CLI that does not read the key from
its file descriptor would otherwise go on with whatever other login it finds. The CLI here is a script, started
through moshpit's own wrapper; `tests/test_agent_bash_key.py` has the same with the real CLI."""

import json
import os
import subprocess

import pytest

from moshpit.privacy import short_reason
from moshpit.workers.claude import ClaudeAdapter, stage_wrapper
from tests.fakes import FakeSDK
from tests.test_cli_version import cli, start  # noqa: F401  (`cli` is a fixture)

USES_THE_KEY = {"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}


def answering(status: str, exit_code: int = 0) -> str:
    """A new enough CLI whose `auth status` prints `status`."""
    return (f"case \"$*\" in --version) echo 2.1.337 ;; *'auth status') printf '%s\\n' '{status}'; exit {exit_code} ;;"
            " *) exit 9 ;; esac")


def test_a_cli_that_uses_the_key_starts(tmp_path, cli):  # noqa: F811
    cli(answering(json.dumps(USES_THE_KEY)))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk), env={"ANTHROPIC_API_KEY": "FAKE-key"})
    assert len(sdk.clients) == 1


@pytest.mark.parametrize("status, exit_code", [
    (json.dumps(USES_THE_KEY | {"loggedIn": False}), 0),
    (json.dumps(USES_THE_KEY | {"authMethod": "claude.ai"}), 0),
    (json.dumps(USES_THE_KEY | {"apiKeySource": "/login managed key"}), 0),
    (json.dumps(USES_THE_KEY), 1),
    ("[]", 0),
    ("Logged in", 0),
], ids=["not logged in", "a seat login", "another key", "the command failed", "not an object", "not JSON"])
@pytest.mark.parametrize("resume", [False, True], ids=["start", "resume"])
def test_no_run_starts_on_a_cli_that_does_not_say_it_uses_the_key(tmp_path, cli, status, exit_code,  # noqa: F811
                                                                  resume):
    cli(answering(status, exit_code))
    sdk = FakeSDK()
    with pytest.raises(RuntimeError) as refused:
        start(tmp_path, ClaudeAdapter(sdk), resume, env={"ANTHROPIC_API_KEY": "FAKE-key"})
    assert not sdk.clients
    said = short_reason(f"{type(refused.value).__name__}: {refused.value}")  # as a run records it
    assert str(refused.value) in said, "cut or scrubbed"
    assert "API key" in said and "`uv sync`" in said and "`claude update`" in said
    assert "own config" in said and "in time" in said  # the other causes


def test_the_question_is_asked_with_the_settings_of_the_run(tmp_path, cli):  # noqa: F811
    """This CLI says yes only when it is given the setting that blanks the key name over its own config."""
    yes = json.dumps(USES_THE_KEY)
    cli("""case "$*" in --version) echo 2.1.337 ;; *'--settings {'*'"ANTHROPIC_API_KEY": ""'*'auth status') """
        f"printf '%s\\n' '{yes}' ;; *) exit 9 ;; esac")
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk), env={"ANTHROPIC_API_KEY": "FAKE-key"})
    assert len(sdk.clients) == 1


def test_a_run_without_a_key_does_not_ask(tmp_path, cli):  # noqa: F811
    cli(answering("{}", 1))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert len(sdk.clients) == 1


def test_a_shell_that_puts_a_here_document_in_a_file_puts_the_key_beside_the_wrapper(tmp_path):
    """dash gives the CLI a pipe. bash before 5.1, here in its 5.0 mode, makes a deleted file in TMPDIR."""
    wrapper = stage_wrapper(tmp_path / "data")
    shown = tmp_path / "shown"
    shown.write_text('#!/bin/sh\nreadlink /proc/self/fd/3\necho "TMPDIR=$TMPDIR"\n')
    shown.chmod(0o755)
    env = {"PATH": os.environ["PATH"], "BASH_COMPAT": "50", "TMPDIR": str(tmp_path), "ANTHROPIC_API_KEY": "FAKE-key",
           "MOSHPIT_CHILD_CLI": str(shown), "MOSHPIT_CHILD_KEEP": "ANTHROPIC_API_KEY TMPDIR"}
    out = subprocess.run(["bash", wrapper], env=env, capture_output=True, text=True, check=True, timeout=30).stdout
    target, tmpdir = out.splitlines()
    assert target.startswith(os.path.dirname(wrapper) + "/"), out
    assert tmpdir == f"TMPDIR={tmp_path}"  # the CLI keeps its own
