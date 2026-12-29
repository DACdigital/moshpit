"""In API key mode a command of an agent has no API key, and the CLI still signs its model requests with it. Real CLI,
real bubblewrap and socat, a fake model and a fake key: these tests fail, and do not skip, without the sandbox tools."""

import json
import shlex

import pytest

from moshpit.workers import claude
from moshpit.workers.claude import resolve_cli
from tests.test_sandbox_real_cli import disk, drive  # noqa: F401  (`disk` is a fixture)

# Built from parts, so that neither this file nor a command line holds the whole value.
KEY = "-".join(["FAKE", "agent", "shell", "key"])

# A second made-up key, for the CLI's own config file.
OTHER = "-".join(["FAKE", "config", "key"])

# Run by Bash: looks in its own env, in the env and command line of every process it can see (Bash is one of them) and
# in every file it was started with already open.
LOOK = """
import glob, os
keys = [("-".join(parts)).encode() for parts in (["FAKE", "agent", "shell", "key"], ["FAKE", "config", "key"])]
found = ["own env" for value in os.environ.values() if any(key.decode() in value for key in keys)]
read = 0
for path in glob.glob("/proc/[0-9]*/environ") + glob.glob("/proc/[0-9]*/cmdline"):
    try:
        data = open(path, "rb").read()
    except OSError:
        continue
    read += 1
    found += [path] if any(key in data for key in keys) else []
for fd in [int(name) for name in os.listdir("/proc/self/fd") if int(name) > 2]:
    try:
        os.set_blocking(fd, False)
        data = os.read(fd, 65536)
        found += [f"descriptor {fd}"] if any(key in data for key in keys) else []
    except OSError:
        pass
print("looked at", "some" if read else "no", "processes; found:", found)
"""


@pytest.fixture(autouse=True)
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


def seat_login(folder) -> None:
    """A made-up seat login in the config folder of the run: another credential the CLI could use."""
    config = folder / "config"
    config.mkdir()
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "FAKE-seat-access", "refreshToken": "FAKE-seat-refresh", "expiresAt": 4102444800000,
        "scopes": ["user:inference", "user:profile"], "subscriptionType": "max"}}))


def test_bash_and_a_program_it_starts_cannot_read_the_api_key(disk):  # noqa: F811
    seat_login(disk)
    # A run loads no settings file, so this helper is not used and does not stop the start.
    (disk / "config" / "settings.json").write_text(json.dumps({"apiKeyHelper": "echo FAKE-helper"}))
    work = disk / "work"
    work.mkdir()
    (work / "look.py").write_text(LOOK)
    signed: list = []

    _, _, results = drive(disk, ["env; cat /proc/[0-9]*/environ", "python3 look.py"], api_key=KEY, keys=signed)

    assert signed and set(signed) == {KEY}  # the CLI works, with this key
    assert len(results) == 2 and "ANTHROPIC_BASE_URL" in str(results[0]) and KEY not in str(results), results
    assert "looked at some processes; found: []" in str(results[1]), results


def own_config(folder, env: dict) -> None:
    """The CLI applies the `env` of its own config file over the env it was started with."""
    config = folder / "config"
    config.mkdir()
    (config / ".claude.json").write_text(json.dumps({"env": env}))


@pytest.mark.parametrize("env, mode", [
    ({"ANTHROPIC_API_KEY": OTHER}, "build"),
    ({"ANTHROPIC_API_KEY": OTHER}, "plan"),
    ({"ANTHROPIC_CUSTOM_HEADERS": f"x-api-key: {OTHER}"}, "build"),
    ({"ANTHROPIC_CUSTOM_HEADERS": f"Authorization: Bearer {OTHER}"}, "build"),
], ids=["a key", "a key, read only", "a key header", "another auth header"])
def test_a_credential_in_the_clis_own_config_is_not_used(disk, env, mode):  # noqa: F811
    own_config(disk, env)
    work = disk / "work"
    work.mkdir()
    (work / "look.py").write_text(LOOK)
    signed: list = []

    _, _, results = drive(disk, ["python3 look.py"], api_key=KEY, keys=signed, mode=mode)

    assert signed and set(signed) == {KEY}
    assert len(results) == 1 and "looked at some processes; found: []" in str(results[0]), results


def test_no_run_starts_with_a_token_in_the_clis_own_config(disk):  # noqa: F811
    own_config(disk, {"ANTHROPIC_AUTH_TOKEN": OTHER})
    signed: list = []

    with pytest.raises(RuntimeError, match="API key"):
        drive(disk, ["true"], api_key=KEY, keys=signed)

    assert signed == []


def test_no_request_is_sent_by_a_cli_that_does_not_read_the_key(disk, monkeypatch):  # noqa: F811
    """The real CLI, started without the name that points it at the descriptor, as by a CLI that does not know it.
    It has a seat login at hand, and must not get to use it."""
    seat_login(disk)
    deaf = disk / "deaf-claude"
    deaf.write_text(f'#!/bin/sh\nunset CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR\nexec {shlex.quote(resolve_cli())} "$@"\n')
    deaf.chmod(0o755)
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(deaf))
    signed: list = []

    with pytest.raises(RuntimeError, match="API key"):
        drive(disk, ["true"], api_key=KEY, keys=signed)

    assert signed == []


@pytest.mark.parametrize("name, mode, key", [
    ("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "build", KEY),
    ("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "plan", KEY),
    ("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "build", None),
], ids=["builds", "read only", "a run without a key"])
def test_the_clis_own_config_does_not_change_what_bash_may_read(disk, name, mode, key):  # noqa: F811
    """With its env scrubbing on, the CLI does not apply the sandbox's file rules."""
    own_config(disk, {name: "1"})
    (disk / "outside").write_text("PLANTED-outside")
    work = disk / "work"
    work.mkdir()

    _, _, results = drive(disk, ["cat ../outside"], api_key=key, mode=mode)

    assert len(results) == 1 and "PLANTED" not in str(results) and "No such file" in str(results), results
