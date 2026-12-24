"""Every program moshpit starts for itself starts in an empty private folder, not in the folder the server is in: a
project there could hold settings the program reads (npx: `.npmrc`)."""

import asyncio
import json
import shutil
import stat
import sys
from pathlib import Path

import pytest

from moshpit import folder_dialog, gitsafe, neutral, sandbox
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
    """A program that appends the folder it was started in to <name>.cwd and prints `says`."""
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!/bin/sh\npwd -P >> '{bin_dir / name}.cwd'\necho '{says}'\n")
    exe.chmod(0o755)
    return exe


def assert_neutral(seen: str, project: Path) -> None:
    lines = seen.split()
    assert lines and all(line == str(Path(neutral.folder()).resolve()) for line in lines)
    assert not Path(lines[0]).is_relative_to(project.resolve())


def test_the_folder_is_private_empty_and_kept(project):
    d = Path(neutral.folder())
    assert stat.S_IMODE(d.stat().st_mode) == 0o700 and not list(d.iterdir())
    assert neutral.folder() == str(d)
    shutil.rmtree(d)  # a cleaner of the temp dir
    assert Path(neutral.folder()).is_dir()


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


def test_the_folder_dialog(project):
    p = folder_dialog._popen([sys.executable, "-c", "import os; print(os.getcwd())"])
    out, _ = p.communicate(timeout=30)
    assert_neutral(out, project)


def test_the_git_version_read(project, tmp_path, monkeypatch):
    fake_program(tmp_path / "bin", "git", "git version 2.43.0")
    monkeypatch.setattr(gitsafe, "FIXED_PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert "2.43.0" in gitsafe._git_version_text()
    assert_neutral((tmp_path / "bin" / "git.cwd").read_text(), project)


def test_the_sandbox_probes(project, tmp_path, monkeypatch):
    for name in ("bwrap", "unshare"):
        fake_program(tmp_path / "bin", name)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.setattr(sandbox, "_probe", {})
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert sandbox.available() == (True, "") and nested_available() == (True, "")
    seen = (tmp_path / "bin" / "bwrap.cwd").read_text()
    assert len(seen.split()) == 3
    assert_neutral(seen, project)
