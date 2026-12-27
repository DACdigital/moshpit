"""The sign-in check asks the CLI that the runs use, and a person who is not signed in learns how to do it: the page says
where to look, the server's terminal shows the command. The CLIs are fake."""

import asyncio
import logging
import re
import shlex
import subprocess

import pytest

from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from moshpit.workers import claude
from moshpit.workers.base import AuthStatus, Seat
from tests.test_neutral_folder import fake_program
from tests.test_runs import env, finish_behavior  # noqa: F401  (env is a fixture)

RESOLVE_CLI = claude.resolve_cli  # taken at import: tests/conftest.py replaces it for every test
NO = '{"loggedIn": false, "authMethod": "none"}'
YES = '{"loggedIn": true, "authMethod": "claude.ai"}'
SAYS = "not signed in. The terminal of the moshpit server shows the command to sign in; then try again"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """The CLI of the runs, in a folder that is not on PATH."""
    def make(says):
        exe = fake_program(tmp_path / "of the runs", "claude", says)
        monkeypatch.setattr(claude, "resolve_cli", lambda: str(exe))
        return exe
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return make


def check(seat=None) -> AuthStatus:
    return asyncio.run(claude.ClaudeAdapter().check(seat))


def test_the_check_needs_no_claude_on_the_path(cli):
    cli(YES)
    assert check().ok


@pytest.mark.parametrize(("runs", "path"), [(YES, NO), (NO, YES)], ids=["runs signed in", "path signed in"])
def test_another_claude_on_the_path_is_not_asked(cli, tmp_path, monkeypatch, runs, path):
    cli(runs)
    fake_program(tmp_path / "bin", "claude", path)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert check().ok is (runs == YES)
    assert not (tmp_path / "bin" / "claude.args").exists()


def test_an_update_that_removes_the_old_cli_is_seen_by_the_check(cli, tmp_path, monkeypatch):
    """An own CLI: the name is a link to one file per version. Only the SDK's search, which finds its own CLI, is replaced."""
    old, new = fake_program(tmp_path / "v1", "claude", NO), fake_program(tmp_path / "v2", "claude", YES)
    link = tmp_path / "claude"
    link.symlink_to(old)
    monkeypatch.setattr(claude, "resolve_cli", RESOLVE_CLI)
    monkeypatch.setattr(claude, "_cli_path", None)
    monkeypatch.setattr(SubprocessCLITransport, "_find_cli", lambda self: str(link))
    assert str(old) in check().sign_in
    link.unlink()
    link.symlink_to(new)
    old.unlink()
    assert check().ok
    assert claude.resolve_cli() == str(new.resolve()), "the run that follows starts the CLI that was asked"


@pytest.mark.parametrize("own_folder", [True, False])
def test_the_command_to_sign_in_can_be_pasted_into_a_shell(cli, tmp_path, own_folder):
    exe, folder = cli(NO), str(tmp_path / "it's a seat")
    st = check(Seat("s1", folder if own_folder else None))
    assert not st.ok and st.detail == SAYS and str(tmp_path) not in st.detail
    start = [f"CLAUDE_CONFIG_DIR={folder}"] if own_folder else ["env", "-u", "CLAUDE_CONFIG_DIR"]
    assert shlex.split(st.sign_in) == [*start, str(exe), "auth", "login"]
    assert not any("s1" in re.split(r"[/=]", word) for word in shlex.split(st.sign_in)), "the seat id is not in it"


@pytest.mark.parametrize("own_folder", [True, False])
def test_a_config_folder_set_in_the_persons_terminal_is_not_used(cli, tmp_path, own_folder):
    exe = cli(NO)
    sign_in = check(Seat("s1", str(tmp_path / "a seat") if own_folder else None)).sign_in
    exe.write_text('#!/bin/sh\necho "${CLAUDE_CONFIG_DIR-none}"\n')
    ran = subprocess.run(["sh", "-c", sign_in], env={"PATH": "/usr/bin:/bin", "CLAUDE_CONFIG_DIR": "/another"},
                         capture_output=True, text=True, timeout=30)
    assert ran.stdout.strip() == (str(tmp_path / "a seat") if own_folder else "none")


def test_the_command_names_the_config_folder_of_the_server_when_the_seat_has_none(cli, monkeypatch):
    cli(NO)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/srv/claude")
    assert check().sign_in.startswith("CLAUDE_CONFIG_DIR=/srv/claude ")


def missing(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", lambda: "/no/such/claude")


def not_found(monkeypatch):
    def refuse():
        raise RuntimeError("the claude CLI was not found")
    monkeypatch.setattr(claude, "resolve_cli", refuse)


@pytest.mark.parametrize("wrong", ["", "[]", missing, not_found])
def test_a_check_with_no_answer_says_so(cli, monkeypatch, wrong):
    cli(wrong if isinstance(wrong, str) else "")
    if not isinstance(wrong, str):
        wrong(monkeypatch)
    st = check()
    assert not st.ok and st.detail.strip() and "/no/such" not in st.detail and not st.sign_in


# what a run says ---------------------------------------------------------------------------------------------------

def test_a_run_says_where_the_command_is_and_the_terminal_shows_it_once(env, caplog):  # noqa: F811
    signed_out = AuthStatus(False, None, SAYS, sign_in="'/a b/claude' auth login")
    answers = [signed_out, signed_out, AuthStatus(True, "claude.ai"), signed_out]
    env.sdk.behavior = finish_behavior()

    async def auth(seat):
        return answers.pop(0)

    env.mgr.adapter.check = auth

    def shown():
        return [r.getMessage() for r in caplog.records if "auth login" in r.getMessage()]

    async def go():
        for n, told in enumerate([1, 1, 1, 2], start=1):  # once, not again, signed in, signed out again
            await env.mgr.start_run("demo", "A-05", env.task())
            await env.until(lambda n=n: env.run(f"A-05.{n}")["status"] in ("failed", "finished"))
            assert len(shown()) == told, n

    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    assert "'/a b/claude' auth login" in shown()[0]
    assert env.events("A-05.1", "error")[0]["message"] == f"seat login failed: {SAYS}"


def test_a_run_never_ends_with_an_empty_reason(env):  # noqa: F811
    async def bad(seat):
        return AuthStatus(False, None, " ")

    env.mgr.adapter.check = bad

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())

    asyncio.run(go())
    assert env.events("A-05.1", "error")[0]["message"].removeprefix("seat login failed:").strip()
