"""The run manager's data folder is the database's folder, as for the push and pull request settings. A server with the
default database keeps ~/.moshpit. HOME is a temporary folder in every test."""

import logging

import pytest

from moshpit import sandbox
from moshpit.api import create_app
from moshpit.runs.manager import deny_read

OLD = "integrations.yaml"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MOSHPIT_DB", raising=False)
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def old_files(home):
    """What a server with its own database left in ~/.moshpit before."""
    (home / ".moshpit" / "handoff" / "lead-demo").mkdir(parents=True)
    (home / ".moshpit" / "handoff" / "lead-demo" / "A-01.1.md").write_text("note\n")
    (home / ".moshpit" / OLD).write_text("{}\n")
    return sorted(p for p in (home / ".moshpit").rglob("*"))


def test_the_default_server_keeps_the_folder_in_home(home):
    assert create_app().state.runs.data_dir == home / ".moshpit"


@pytest.mark.parametrize("how", ["argument", "environment"])
def test_a_server_with_its_own_database_keeps_its_run_files_beside_it(home, tmp_path, monkeypatch, how):
    db_path = tmp_path / "own" / "m.db"
    db_path.parent.mkdir()
    if how == "environment":
        monkeypatch.setenv("MOSHPIT_DB", str(db_path))
    app = create_app(db_path if how == "argument" else None)
    assert app.state.runs.data_dir == db_path.parent


def test_a_relative_database_path_gives_an_absolute_folder(home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert create_app("m.db").state.runs.data_dir == tmp_path


def test_start_says_once_that_the_old_files_are_not_read_and_leaves_them(home, tmp_path, caplog):
    before = old_files(home)
    (tmp_path / "own").mkdir()
    with caplog.at_level(logging.WARNING):
        create_app(tmp_path / "own" / "m.db")
    lines = [r.getMessage() for r in caplog.records if "no longer read" in r.getMessage()]
    assert len(lines) == 1 and str(home / ".moshpit") in lines[0] and "\n" not in lines[0]
    assert sorted(p for p in (home / ".moshpit").rglob("*")) == before


@pytest.mark.parametrize("own", [False, True], ids=["default server", "nothing old"])
def test_start_says_nothing_when_no_old_files_are_left_behind(home, tmp_path, caplog, own):
    if not own:
        old_files(home)
    (tmp_path / "own").mkdir()
    with caplog.at_level(logging.WARNING):
        create_app(tmp_path / "own" / "m.db" if own else None)
    assert not [r for r in caplog.records if "no longer read" in r.getMessage()]


@pytest.mark.parametrize("how", ["argument", "environment"])
def test_agents_and_project_commands_still_cannot_read_the_folder_in_home(home, tmp_path, conn, monkeypatch, how):
    old_files(home)
    db_path = tmp_path / "own" / "m.db"
    db_path.parent.mkdir()
    if how == "environment":
        monkeypatch.setenv("MOSHPIT_DB", str(db_path))
    app = create_app(db_path if how == "argument" else None)
    project = {"id": "demo", "repo_path": str(tmp_path / "repo")}
    denied = deny_read(conn, project, app.state.runs.data_dir)
    assert str(home / ".moshpit") in denied and str(db_path.parent) in denied
    hidden = sandbox.secret_paths(None)
    assert home / ".moshpit" in hidden and db_path.parent in hidden


def test_a_push_key_named_only_in_the_old_settings_stays_denied(home, tmp_path, conn):
    (home / ".moshpit").mkdir()
    key = tmp_path / "keys" / "deploy"
    (home / ".moshpit" / OLD).write_text(f"demo:\n  push:\n    key: {key}\n")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('demo', 'u', 'Demo', ?, 'now')",
                 (str(tmp_path / "repo"),))
    project = {"id": "demo", "repo_path": str(tmp_path / "repo")}
    assert str(key) in deny_read(conn, project, tmp_path / "own")
