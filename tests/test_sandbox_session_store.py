"""The sandbox hides the Claude session store (full transcripts) from commands, and leaves the rest of ~/.claude as it
was. Real bwrap, FAKE files in a fake home only."""

import shutil

import pytest

from tests.test_sandbox_isolation import SECRET, World

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

# Spelled out, not read from sandbox.HIDDEN_IN_HOME: a list taken from the code would lose an entry with the entry.
STORE = [".claude/projects/x/y.jsonl", ".claude/todos/t.json", ".claude/sessions/s.json"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    for rel in STORE:
        (w.home / rel).parent.mkdir(parents=True, exist_ok=True)
        (w.home / rel).write_text(SECRET)
    (w.home / ".claude" / "CLAUDE.md").write_text("fine-notes")
    return w


@pytest.mark.parametrize("rel", STORE)
def test_a_session_store_file_is_not_readable(world, rel):
    folder = "/".join(rel.split("/")[:2])
    r = world.run(f"cat '{world.home}/{rel}' >&2; ls -A '{world.home}/{folder}' 2>/dev/null; true")
    assert SECRET not in r.output and rel.split("/")[-1] not in r.stdout, r.output


@pytest.mark.parametrize("rel", STORE)
def test_a_session_store_dir_bound_on_request_stays_hidden(world, rel):
    folder = world.home / "/".join(rel.split("/")[:2])
    r = world.run(f"cat '{world.home}/{rel}' 2>&1; true", ro=[folder])
    assert SECRET not in r.output, r.output


def test_the_rest_of_the_claude_dir_is_unchanged(world):
    r = world.run(f"cat '{world.home}/.claude/CLAUDE.md' 2>&1; true", ro=[world.home / ".claude" / "CLAUDE.md"])
    assert "fine-notes" in r.output, r.output
