"""The run manager's data folder is the database's folder, as for the push and pull request settings. A server with the
default database keeps ~/.moshpit. HOME is a temporary folder in every test."""

import asyncio
import logging
from pathlib import Path

import pytest

from moshpit import sandbox
from moshpit.api import RUN_FILES, create_app
from moshpit.runs import scratch, uvcache
from moshpit.runs.manager import deny_read
from tests.run_env import Env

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


@pytest.mark.parametrize("name", ["integrations.yaml", "read-programs.json", "handoff", "evidence", "tests"])
def test_start_names_each_old_file_that_is_left_alone(home, tmp_path, caplog, name):
    (home / ".moshpit").mkdir()
    (home / ".moshpit" / name).write_text("x\n")
    (tmp_path / "own").mkdir()
    with caplog.at_level(logging.WARNING):
        create_app(tmp_path / "own" / "m.db")
    lines = [r.getMessage() for r in caplog.records if "no longer read" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith(f"{name} in ") and "Copy them there" in lines[0]
    assert name in RUN_FILES


def test_a_default_folder_that_is_a_link_gives_no_warning(home, tmp_path, caplog):
    (tmp_path / "disk").mkdir()
    (home / ".moshpit").symlink_to(tmp_path / "disk")
    (tmp_path / "disk" / OLD).write_text("{}\n")
    with caplog.at_level(logging.WARNING):
        create_app()
    assert not [r for r in caplog.records if "no longer read" in r.getMessage()]


def test_a_database_in_a_folder_with_a_read_only_parent_still_gets_its_run_folders(home, tmp_path):
    own = tmp_path / "srv" / "moshpit"
    own.mkdir(parents=True)
    own.parent.chmod(0o555)
    try:
        mgr = create_app(own / "m.db").state.runs
        tmp, lock = scratch.create(mgr.run_dir)
        cache, held = uvcache.open_task(mgr.run_dir, "demo", "T-1")
    finally:
        own.parent.chmod(0o755)
    assert mgr.data_dir == own
    assert tmp.parent == home / ".moshpit-scratch" and cache.parent == home / ".moshpit-uv-cache"


def test_a_run_gets_its_scratch_and_cache_beside_the_run_dir(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    env = Env(tmp_path, repo, monkeypatch, run_dir=tmp_path / "home" / ".moshpit")
    (tmp_path / "home").mkdir()
    seen = []

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.settle()
        seen.extend((Path(lv.spec.scratch), Path(lv.spec.uv_cache)) for lv in env.mgr.live.values())
        await env.mgr.stop_all()

    try:
        asyncio.run(go())
    finally:
        env.close()
    tmp, cache = seen[0]
    assert tmp.parent == tmp_path / "home" / ".moshpit-scratch"
    assert cache.parent == tmp_path / "home" / ".moshpit-uv-cache"
