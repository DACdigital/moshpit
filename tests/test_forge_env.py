"""The forge token never reaches a child process that runs project or agent-written code."""

import pytest

from moshpit.flow import checks
from moshpit.privacy import forge_free_env
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git
from tests.test_sandbox_network import fake_pasta  # noqa: F401  (fixture)

VAR = "MOSHPIT_FORGE_FAKE_X"


def test_the_helper_drops_every_forge_variable_and_keeps_the_rest():
    base = {"PATH": "/bin", "MOSHPIT_FORGE_A": "FAKE-1", "MOSHPIT_FORGE_": "FAKE-2", "MOSHPIT_X": "k"}
    assert forge_free_env(base) == {"PATH": "/bin", "MOSHPIT_X": "k"}


def test_the_helper_reads_the_process_env_by_default(monkeypatch):
    monkeypatch.setenv(VAR, "FAKE-secret")
    env = forge_free_env()
    assert VAR not in env and "PATH" in env


def test_the_test_command_does_not_see_the_forge_token(conn, repo, tmp_path, monkeypatch):
    monkeypatch.setenv(VAR, "FAKE-secret")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    run_git(repo, "branch", "task/T-1")  # the checks pin the task branch's commit
    project = {"id": "p", "test_command": "env", "repo_path": str(repo)}
    task = {"id": "T-1", "worktree_path": str(repo), "branch": "task/T-1"}
    out = checks.run_checks(conn, None, project, task, tmp_path)
    assert out and out[0]["outcome"] == "pass"
    log = next((tmp_path / "tests" / "T-1").glob("*-tests.log")).read_text()
    assert "PATH=" in log and VAR not in log and "FAKE-secret" not in log


def test_the_setup_command_does_not_see_the_forge_token(repo, monkeypatch, fake_pasta):  # a shim for the user-mode network
    monkeypatch.setenv(VAR, "FAKE-secret")
    wt = WorktreeManager(repo, setup_command="env > setup.env").create("T-3")
    text = (wt.path / "setup.env").read_text()
    assert "PATH=" in text and VAR not in text and "FAKE-secret" not in text


@pytest.mark.parametrize("name", ["MOSHPIT_FORGE_A", "MOSHPIT_FORGE_ACME_2"])
def test_forge_names_are_dropped_whatever_their_digits(name):
    assert name not in forge_free_env({name: "FAKE"})
