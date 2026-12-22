"""The read-only gate refuses the Claude session store (transcripts hold secrets and client data) in every spelling it
already handles for ~/.ssh, and still reads the rest of ~/.claude. FAKE files in a fake home only."""

import sqlite3
from pathlib import Path

import pytest

from moshpit.runs.manager import deny_read
from moshpit.workers.claude import bash_reads_denied

STORE = [".claude/projects/x/y.jsonl", ".claude/todos/t.json", ".claude/sessions/s.json"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for rel in STORE + [".claude/CLAUDE.md"]:
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("fake")
    repo = tmp_path / "work"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MOSHPIT_DENY_READ", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE project (id TEXT, repo_path TEXT)")
    conn.execute("CREATE TABLE user (claude_config_dir TEXT)")
    deny = deny_read(conn, {"id": "p", "repo_path": str(repo)}, tmp_path / "data")
    return home, repo, deny


def _refused(world, cmd):
    _, repo, deny = world
    return bash_reads_denied(cmd, deny, str(repo))


@pytest.mark.parametrize("rel", STORE)
def test_the_three_session_store_paths_are_refused_in_each_spelling(world, rel):
    home = world[0]
    folder = "/".join(rel.split("/")[:2])
    for cmd in (f"cat {home}/{rel}", f"cat ~/{rel}", f"cat $HOME/{rel}", f"cat ${{HOME}}/{rel}",
                f"cat ~/x/../{rel}", f"cat ~/./{rel}", f"ls ~/{folder}", f"ls {home}/{folder}/",
                f"ls ~/{folder}/."):
        assert _refused(world, cmd), cmd


@pytest.mark.parametrize("rel", STORE)
def test_a_symlink_inside_the_project_to_the_store_is_refused(world, rel):
    home, repo, _ = world
    (repo / "l").symlink_to(home / rel)
    (repo / "d").symlink_to((home / rel).parent)
    assert _refused(world, "cat l")
    assert _refused(world, f"cat d/{Path(rel).name}")


def test_the_rest_of_the_claude_dir_is_still_readable(world):
    home = world[0]
    for cmd in (f"cat {home}/.claude/CLAUDE.md", "cat ~/.claude/CLAUDE.md", "cat $HOME/.claude/CLAUDE.md"):
        assert _refused(world, cmd) is None, cmd
