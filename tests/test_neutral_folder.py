"""Every program moshpit starts for itself starts in an empty private folder, not in the folder the server is in: a
project there could hold settings the program reads (npx: `.npmrc`)."""

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from moshpit import cli, folder_dialog, gitsafe, neutral, sandbox
from moshpit.api import create_app
from moshpit.integrations import plane
from moshpit.workers import claude

nested_available = sandbox.nested_available  # the real one: conftest answers for it in every test


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    """The server was started here."""
    d = tmp_path / "project"
    d.mkdir()
    (d / ".npmrc").write_text("registry=http://127.0.0.1:1/\n")
    monkeypatch.chdir(d)
    return d


def fake_program(bin_dir: Path, name: str, says: str = "") -> Path:
    """A program that appends the folder it was started in to <name>.cwd, its arguments to <name>.args, and prints
    `says`."""
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!/bin/sh\npwd -P >> '{bin_dir / name}.cwd'\necho \"$@\" >> '{bin_dir / name}.args'\necho '{says}'\n")
    exe.chmod(0o755)
    return exe


def assert_neutral(seen: str, project: Path) -> None:
    lines = seen.split()
    assert lines and all(line == str(Path(neutral.folder()).resolve()) for line in lines)
    assert not Path(lines[0]).is_relative_to(project.resolve())


def test_the_folder_is_private_empty_and_in_the_data_dir(project, tmp_path):
    neutral.use(tmp_path / "data")
    d = Path(neutral.folder())
    assert d == (tmp_path / "data").resolve() / "neutral"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700 and not list(d.iterdir())
    d.rmdir()
    assert neutral.folder() == str(d) and d.is_dir()
    (tmp_path / "taken").write_text("")
    neutral.use(tmp_path / "taken")  # a file where the data dir should be
    with pytest.raises(neutral.Refused, match="cannot be made"):
        neutral.folder()


@pytest.mark.parametrize("wrong", ["link", "file", "mode", "owner"])
def test_a_folder_that_is_not_ours_alone_is_refused_and_nothing_starts(project, tmp_path, monkeypatch, wrong):
    d = Path(neutral.folder())
    if wrong == "mode":
        d.chmod(0o755)
    elif wrong == "owner":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    else:
        d.rmdir()
        d.symlink_to(project) if wrong == "link" else d.write_text("")
        d.chmod(0o700)  # so that the type alone refuses it (a link: its target)
    with pytest.raises(neutral.Refused):
        neutral.folder()
    bin_dir = tmp_path / "bin"
    for name in ("bwrap", "unshare", "claude", "zenity", "git"):
        fake_program(bin_dir, name)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(gitsafe, "FIXED_PATH", str(bin_dir))
    monkeypatch.setattr(sandbox, "_probe", {})
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert not sandbox.available()[0] and not nested_available()[0] and not sandbox._probe  # asked again next time
    assert not asyncio.run(claude.ClaudeAdapter().check(None)).ok
    monkeypatch.setattr(claude, "cli_launch", lambda env: ("/bin/false", {}))
    assert asyncio.run(claude.ClaudeAdapter().usage(None)) is None
    with pytest.raises(folder_dialog.DialogError, match="neutral"):
        folder_dialog.choose_folder()
    with pytest.raises(gitsafe.GitTooOld, match="neutral"):
        gitsafe._git_version_text()
    mcp = tmp_path / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"plane": {"command": str(bin_dir / "claude")}}}))

    async def start():
        async with plane.stdio_session({"mcp_config": str(mcp)}):
            pass

    with pytest.raises(plane.NoPlaneServer, match="neutral"):
        asyncio.run(start())
    cli = str(bin_dir / "claude")
    with pytest.raises(RuntimeError, match="neutral"):
        asyncio.run(claude.cli_version_line(cli, {"MOSHPIT_CHILD_CLI": cli}, 20))
    assert not list(bin_dir.glob("*.cwd"))


def test_the_plane_server(project, tmp_path):
    seen = tmp_path / "seen"
    mcp = tmp_path / "mcp.json"
    server = {"command": "/bin/sh", "args": ["-c", f"pwd -P > {seen}"]}
    mcp.write_text(json.dumps({"mcpServers": {"plane": server}}))

    async def start():
        async with plane.stdio_session({"mcp_config": str(mcp)}):
            pass

    with pytest.raises((plane.NoPlaneServer, ExceptionGroup)):  # this one says nothing and ends
        asyncio.run(start())
    assert_neutral(seen.read_text(), project)


@pytest.mark.parametrize("entry", ["absolute", "relative"])
def test_auth_status(project, tmp_path, monkeypatch, entry):
    bin_dir = tmp_path / "bin" if entry == "absolute" else project / "bin"
    fake_program(bin_dir, "claude", '{"loggedIn": true}')
    monkeypatch.setenv("PATH", f"{bin_dir if entry == 'absolute' else 'bin'}:/usr/bin:/bin")
    assert asyncio.run(claude.ClaudeAdapter().check(None)).ok
    assert_neutral((bin_dir / "claude.cwd").read_text(), project)


def test_the_usage_probe(project, monkeypatch):
    seen = []

    class Client:
        def __init__(self, options):
            seen.append(str(Path(options.cwd).resolve()))

        async def connect(self):
            raise RuntimeError("enough")

        async def disconnect(self):
            pass

    monkeypatch.setattr(claude, "cli_launch", lambda env: ("/bin/false", {}))
    assert asyncio.run(claude.ClaudeAdapter(client_factory=Client).usage(None)) is None
    assert_neutral(seen[0], project)


def test_the_cli_version_check(project, tmp_path):
    exe = fake_program(tmp_path / "bin", "claude", "2.1.300")
    env = {"PATH": "/usr/bin:/bin", "MOSHPIT_CHILD_CLI": str(exe)}
    assert asyncio.run(claude.cli_version_line(str(exe), env, 20)) == b"2.1.300\n"
    assert_neutral((tmp_path / "bin" / "claude.cwd").read_text(), project)


@pytest.mark.parametrize("entry", ["absolute", "relative"])
def test_the_folder_dialog(project, tmp_path, monkeypatch, entry):
    bin_dir = tmp_path / "bin" if entry == "absolute" else project / "bin"
    fake_program(bin_dir, "zenity", "/chosen")
    monkeypatch.setenv("PATH", f"{bin_dir if entry == 'absolute' else 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    assert folder_dialog.choose_folder() == "/chosen"
    assert_neutral((bin_dir / "zenity.cwd").read_text(), project)


def test_the_git_version_read(project, tmp_path, monkeypatch):
    fake_program(tmp_path / "bin", "git", "git version 2.43.0")
    monkeypatch.setattr(gitsafe, "FIXED_PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert "2.43.0" in gitsafe._git_version_text()
    assert_neutral((tmp_path / "bin" / "git.cwd").read_text(), project)


@pytest.mark.parametrize("entry", ["absolute", "relative"])
def test_the_sandbox_probes(project, tmp_path, monkeypatch, entry):
    bin_dir = tmp_path / "bin" if entry == "absolute" else project / "bin"
    for name in ("bwrap", "unshare"):
        fake_program(bin_dir, name)
    monkeypatch.setenv("PATH", f"{bin_dir if entry == 'absolute' else 'bin'}:/usr/bin:/bin")
    monkeypatch.setattr(sandbox, "_probe", {})
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert sandbox.available() == (True, "") and nested_available() == (True, "")
    seen = (bin_dir / "bwrap.cwd").read_text()
    assert len(seen.split()) == 3
    assert_neutral(seen, project)
    assert f"-- {bin_dir / 'unshare'} " in (bin_dir / "bwrap.args").read_text()
    fds: list[int] = []
    try:  # a project command starts the same program as the probes asked
        assert sandbox.build_bwrap(["true"], cwd=tmp_path / "bin" if entry == "absolute" else project, kind="test",
                                   fds=fds)[0] == str(bin_dir / "bwrap")
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.parametrize("start", ["server", "command line"])
def test_the_folder_is_beside_the_database_in_use(tmp_path, start):
    data = tmp_path / "elsewhere"
    if start == "server":
        create_app(data / "m.db")
    else:
        cli.main(["mirror", "setup", "nope", "--db", str(data / "m.db")])
    assert Path(neutral.folder()) == data.resolve() / "neutral"
