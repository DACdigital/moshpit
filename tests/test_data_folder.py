"""The run manager's data folder is the database's folder, as for the push and pull request settings. A server with the
default database keeps ~/.moshpit. HOME is a temporary folder in every test."""

import asyncio
import logging
from pathlib import Path

import pytest

from moshpit import sandbox
from moshpit.api import RUN_FILES, create_app
from moshpit.runs import scratch, uvcache
from moshpit.runs.manager import RunError, deny_read
from moshpit.workers import claude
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
    assert len(lines) == 1 and lines[0].startswith(f"{name} in ") and "Copy them there" in lines[0] and "stays while the old files are in place" in lines[0]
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


def test_the_read_only_shell_is_set_up_under_home_when_the_database_parent_is_read_only(home, tmp_path):
    own = tmp_path / "srv" / "moshpit"
    own.mkdir(parents=True)
    own.parent.chmod(0o555)
    try:
        create_app(own / "m.db")
        shell = Path(claude.clean_shell((str(own),)))
    finally:
        own.parent.chmod(0o755)
    assert shell == home / ".moshpit-shell" / "bash"


@pytest.mark.parametrize("small", ["data", "home"])
def test_the_disk_guard_reads_the_data_folder_and_the_run_folders(tmp_path, repo, monkeypatch, small):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", "20")
    free = {tmp_path / "data": 100 << 30, tmp_path / "home": 100 << 30}
    free[tmp_path / small] = 1 << 30
    env = Env(tmp_path, repo, monkeypatch, run_dir=tmp_path / "home" / ".moshpit", disk_free=free.__getitem__)
    try:
        status = env.mgr.disk_status()
    finally:
        env.close()
    assert status["free_bytes"] == 1 << 30 and env.mgr.disk_block()


@pytest.fixture
def apart(tmp_path, repo, monkeypatch):
    """A run manager whose run folders are not beside its data folder."""
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    (tmp_path / "home").mkdir()
    env = Env(tmp_path, repo, monkeypatch, run_dir=tmp_path / "home" / ".moshpit")
    env.scratch = tmp_path / "home" / ".moshpit-scratch"
    env.caches = tmp_path / "home" / ".moshpit-uv-cache"
    yield env
    env.close()


def old_cache(env):
    """The cache of a task that does not exist: the next prune removes it."""
    gone = env.caches / uvcache.name("demo", "gone", uvcache.server_tag(env.mgr.data_dir, env.mgr.run_dir))
    env.caches.mkdir(mode=0o700, exist_ok=True)
    gone.mkdir(mode=0o700)
    return gone


def test_the_end_of_a_run_removes_its_folder_and_prunes_the_caches_beside_the_run_dir(apart):
    env, seen = apart, []

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.settle()
        seen.extend((Path(lv.spec.scratch), lv.spec.closed_roots) for lv in env.mgr.live.values())
        seen.append(old_cache(env))
        await env.mgr.stop_all()
        await env.until(lambda: not seen[0][0].exists() and not seen[1].exists(), what="the run's cleanup")

    asyncio.run(go())
    (tmp, closed), gone = seen
    assert str(env.caches) in closed
    assert not tmp.exists() and not gone.exists()


def test_a_server_with_its_own_database_names_its_caches_and_keeps_those_of_the_default_server(apart):
    env, seen = apart, []
    other = env.caches / uvcache.name("demo", "gone")  # the default server's, of a task this database does not know
    env.caches.mkdir(mode=0o700, exist_ok=True)
    other.mkdir(mode=0o700)

    async def go():
        task = env.task()
        await env.mgr.start_run("demo", "A-05", task)
        await env.settle()
        seen.extend((task, Path(lv.spec.uv_cache)) for lv in env.mgr.live.values())
        await env.mgr.stop_all()

    asyncio.run(go())
    [(task, cache)] = seen
    env.mgr.recover()
    assert cache.name == uvcache.name("demo", task, uvcache.server_tag(env.mgr.data_dir, env.mgr.run_dir))
    assert cache.name != uvcache.name("demo", task) and cache.exists() and other.exists()


def test_a_start_of_the_server_sweeps_the_folders_beside_the_run_dir(apart):
    env = apart
    env.scratch.mkdir(mode=0o700)
    left = env.scratch / "run-left"
    left.mkdir(mode=0o700)
    gone = old_cache(env)
    env.mgr.recover()
    assert not left.exists() and not gone.exists()


def test_read_paths_from_a_config_inside_the_run_folders_are_refused(apart, monkeypatch):
    env = apart
    (env.scratch / "run-x").mkdir(parents=True)
    config = env.scratch / "run-x" / "config.yaml"
    config.write_text(f"sandbox:\n  read_paths:\n    - {env.scratch.parent}\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(config))

    async def go():
        with pytest.raises(RunError, match="outside every project and run folder"):
            await env.mgr.start_run("demo", "A-05", env.task())
            await env.settle()
            raise AssertionError(env.agent("A-05")["step"])

    asyncio.run(go())
