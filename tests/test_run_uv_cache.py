"""The runs of one task share one uv cache, which moshpit names and another task cannot reach. It goes when the task
is merged or cancelled, and only a cache that no live run holds, of this server or another, is ever removed."""

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.runs import scratch, uvcache
from moshpit.runs.manager import RunManager
from tests.fakes import FakeSDK
from tests.run_env import Env, FakeGate, OkAdapter
from tests.test_runs import finish_behavior, hang_behavior, run
from tests.waiting import until


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def cache_root(env) -> Path:
    d = env.mgr.data_dir.resolve()
    return d.parent / f"{d.name}-uv-cache"


def caches(env) -> list[str]:
    root = cache_root(env)
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def a_project_with_one_dependency(where: Path) -> None:
    """A uv project whose one dependency is a wheel beside it, so `uv sync` needs no network."""
    info = "demo-1.0.dist-info"
    with zipfile.ZipFile(where / "demo-1.0-py3-none-any.whl", "w") as z:
        z.writestr("demo/__init__.py", "X = 1\n" * 1000)
        z.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", f"demo/__init__.py,,\n{info}/METADATA,,\n{info}/WHEEL,,\n{info}/RECORD,,\n")
    (where / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0"\nrequires-python = ">=3.10"\ndependencies = ["demo"]\n'
        '[tool.uv]\npackage = false\n[tool.uv.sources]\ndemo = { path = "demo-1.0-py3-none-any.whl" }\n')


def uv_sync(client) -> None:
    where = Path(client.options.cwd)
    shutil.rmtree(where / ".venv", ignore_errors=True)
    subprocess.run(["uv", "sync", "--offline"], cwd=where, check=True, capture_output=True, timeout=60,
                   env={"PATH": os.environ["PATH"], "HOME": client.options.env["TMPDIR"],
                        "UV_CACHE_DIR": client.options.env["UV_CACHE_DIR"], "UV_PYTHON": sys.executable,
                        "UV_PYTHON_DOWNLOADS": "never"})


def syncing(seen: list):
    async def behavior(client, text):
        if not (Path(client.options.cwd) / "pyproject.toml").exists():
            a_project_with_one_dependency(Path(client.options.cwd))
        uv_sync(client)
        cache = Path(client.options.env["UV_CACHE_DIR"])
        seen.append((cache, uvcache.size(cache)))
        async for msg in finish_behavior()(client, text):
            yield msg
    return behavior


def recording(seen: list, then):
    async def behavior(client, text):
        cache = Path(client.options.env["UV_CACHE_DIR"])
        cache.mkdir(exist_ok=True)
        (cache / "pkg").write_text("x")
        seen.append((cache, client.options.sandbox["filesystem"], Path(client.options.env["TMPDIR"])))
        async for msg in then(client, text):
            yield msg
    return behavior


async def ended(env, rid):
    await env.until(lambda: env.run(rid)["status"] != "running" and not env.mgr.live)


def test_two_runs_of_one_task_keep_one_cache_that_does_not_grow(env):
    seen: list = []
    env.sdk.behavior = syncing(seen)
    tid = env.task()

    async def go():
        first = await env.mgr.start_run("demo", "A-05", tid)
        await ended(env, first["id"])
        second = await env.mgr.start_run("demo", "A-06", tid)
        await ended(env, second["id"])

    run(go())
    (one, size_one), (two, size_two) = seen
    assert one == two and one.parent == cache_root(env)
    assert size_one > 4096 and size_two <= size_one
    assert caches(env) == [one.name]


def test_another_task_cannot_reach_the_cache(env):
    seen: list = []
    env.sdk.behavior = recording(seen, hang_behavior())
    one, two = env.task(), env.task("Add sub()")

    async def go():
        await env.mgr.start_run("demo", "A-05", one)
        await env.mgr.start_run("demo", "A-06", two)
        await env.until(lambda: len(seen) == 2)
        await env.mgr.kill_all()
        await env.until(lambda: not env.mgr.live)

    run(go())
    (first, rules_one, tmp_one), (second, rules_two, tmp_two) = seen
    assert first != second
    for own, tmp, rules, other in ((first, tmp_one, rules_one, second), (second, tmp_two, rules_two, first)):
        assert rules["allowWrite"] == [str(tmp), str(own)] and {str(tmp), str(own)} <= set(rules["allowRead"])
        assert str(cache_root(env)) in rules["denyRead"] and str(other) not in rules["allowRead"]


def test_a_run_without_a_task_has_its_cache_in_its_scratch(env):
    seen: list = []
    env.sdk.behavior = recording(seen, finish_behavior())

    async def go():
        r = await env.mgr.start_lead("demo")
        await env.until(lambda: seen)
        await env.mgr.kill_all()
        await env.until(lambda: env.run(r["id"])["status"] != "running" and not seen[0][2].exists())

    run(go())
    cache, rules, tmp = seen[0]
    assert cache.parent == tmp and not cache.exists() and caches(env) == []
    assert str(cache_root(env)) in rules["denyRead"]


@pytest.mark.parametrize("over", ["done", "cancelled"])
def test_the_cache_goes_when_its_task_is_over(env, over):
    seen: list = []
    env.sdk.behavior = recording(seen, finish_behavior())
    tid = env.task()

    async def go():
        watch = asyncio.create_task(env.mgr.watch_tasks())
        r = await env.mgr.start_run("demo", "A-05", tid)
        await ended(env, r["id"])
        assert caches(env) == [seen[0][0].name]  # the task waits for its merge: the cache stays
        env.conn.execute("UPDATE task SET status = ? WHERE project_id='demo' AND id=?", (over, tid))
        env.conn.commit()
        env.bus.publish({"project_id": "demo", "kind": "task", "task_id": tid, "status": over})
        await env.until(lambda: not caches(env))
        watch.cancel()

    run(go())


def test_a_start_removes_what_is_left_of_finished_tasks_only_and_only_its_own_folders(env, tmp_path):
    live, gone = env.task(), env.task("Add sub()", status="done")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    root = cache_root(env)
    root.mkdir(parents=True, mode=0o700)
    for n in (uvcache.name("demo", live), uvcache.name("demo", gone), "task-unknown", "notes"):
        (root / n).mkdir()
        (root / n / "link").symlink_to(outside)
    (root / "task-alink").symlink_to(outside)

    RunManager(env.db_path, env.bus, env.mgr.adapter, env.gate, env.mgr.data_dir).recover()

    assert caches(env) == sorted([uvcache.name("demo", live), "notes", "task-alink"])
    assert (outside / "keep").read_text() == "keep"


def test_cancelling_a_task_in_the_app_removes_its_cache(tmp_path, repo):
    app = create_app(tmp_path / "db" / "api.db")
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(FakeSDK()), FakeGate(), tmp_path / "data")
    with TestClient(app) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        tid = c.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
        cache, lock = uvcache.open_task(tmp_path / "data", "demo", tid)
        os.close(lock)  # no run holds it
        r = c.post(f"/v1/projects/demo/tasks/{tid}/transition", json={"to": "cancelled"})
        assert r.status_code == 200
        until(lambda: not cache.exists(), "the cache of the cancelled task to go")


def cache_of(env, task: str, bytes_: int, used: float) -> str:
    p, lock = uvcache.open_task(env.mgr.data_dir, "demo", task)
    os.close(lock)
    (p / "blob").write_bytes(os.urandom(bytes_))
    os.utime(p, (used, used))
    return p.name


def test_over_a_cap_the_oldest_idle_caches_go_and_never_one_in_use(env):
    mb = 1 << 20
    big = cache_of(env, "T-1", 3 * mb, 400)
    busy = cache_of(env, "T-2", 3 * mb, 100)
    old = cache_of(env, "T-3", mb, 200)
    new = cache_of(env, "T-4", mb, 300)
    keep = {big, busy, old, new}
    _, held = uvcache.open_task(env.mgr.data_dir, "demo", "T-2")  # a live run
    os.utime(cache_root(env) / busy, (100, 100))

    uvcache.prune(env.mgr.data_dir, keep=keep, task_cap=2 * mb, total_cap=100 * mb)
    assert set(caches(env)) == {busy, old, new}  # over the cap of one task, unless in use

    uvcache.prune(env.mgr.data_dir, keep=keep, task_cap=2 * mb, total_cap=4 * mb + mb // 2)
    assert set(caches(env)) == {busy, new}  # over the cap of all: the least recently used idle one

    uvcache.prune(env.mgr.data_dir, keep=set(), task_cap=0, total_cap=0)
    assert caches(env) == [busy]  # in use: kept, though its task is over and it is over both caps
    os.close(held)


def test_a_second_server_keeps_the_cache_a_live_run_uses_and_the_run_lets_it_go(env, tmp_path):
    env.sdk.behavior = hang_behavior()
    tid = env.task()
    other_db = tmp_path / "other" / "other.db"
    db.init_db(other_db)
    name = uvcache.name("demo", tid)

    def held() -> list[str]:
        paths = []
        for fd in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):
                paths.append(os.readlink(f"/proc/self/fd/{fd}"))
        return [p for p in paths if p.startswith(str(cache_root(env)))]

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.sdk.clients and name in caches(env))
        RunManager(other_db, env.bus, env.mgr.adapter, env.gate, env.mgr.data_dir).recover()  # knows no task
        assert caches(env) == [name]
        await env.mgr.kill_all()
        await env.until(lambda: not held(), what="the cache lock to close")

    run(go())


def test_a_cache_folder_swapped_for_a_link_starts_no_run(env, tmp_path):
    tid = env.task()
    root = cache_root(env)
    root.mkdir(parents=True, mode=0o700)
    (root / uvcache.name("demo", tid)).symlink_to(tmp_path)

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await ended(env, r["id"])
        return r["id"]

    rid = run(go())
    assert env.run(rid)["status"] == "failed" and not env.sdk.clients
    said = " ".join(e["message"] for e in env.events(rid, "error"))
    assert "uv cache of this task is not a folder" in said and str(tmp_path) not in said


def test_a_manager_with_no_event_bus_has_no_tasks_to_watch(env):
    quiet = RunManager(env.db_path, None, env.mgr.adapter, env.gate, env.mgr.data_dir)
    run(asyncio.wait_for(quiet.watch_tasks(), 5))


@pytest.fixture
def deep_and_closed():
    """Fill a folder with one very long chain of folders and close the folder itself, and the last one too if asked."""
    made: list[Path] = []

    def fill(top: Path, close_last: bool = False) -> None:
        made.append(top)
        fd = os.open(top, os.O_RDONLY)
        for _ in range(1500):  # by fd: the whole path is longer than a path may be
            os.mkdir("d", dir_fd=fd)
            below = os.open("d", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = below
        if close_last:
            os.fchmod(fd, 0)
        os.close(fd)
        top.chmod(0)

    yield fill
    for top in made:
        if top.exists():
            top.chmod(0o700)
            subprocess.run(["rm", "-rf", str(top)], check=True, timeout=60)


@pytest.mark.parametrize("close_last", [False, True], ids=["top closed", "top and last closed"])
@pytest.mark.parametrize("root", ["scratch", "uv-cache"])
def test_the_app_starts_with_a_very_deep_closed_folder_in_a_root(tmp_path, monkeypatch, deep_and_closed, root,
                                                                 close_last):
    monkeypatch.setenv("HOME", str(tmp_path))  # the app keeps its data in ~/.moshpit
    data = tmp_path / ".moshpit"
    p, lock = scratch.create(data) if root == "scratch" else uvcache.open_task(data, "demo", "T-1")
    os.close(lock)
    deep_and_closed(p, close_last)
    with TestClient(create_app(tmp_path / "app.db")) as c:
        assert c.get("/v1/health").status_code == 200


def test_a_very_deep_closed_cache_stops_no_cleanup_of_the_others(env, deep_and_closed):
    names = {t: uvcache.name("demo", env.task(t, status="done")) for t in ("one", "two", "three")}
    cache_root(env).mkdir(parents=True, mode=0o700)
    for n in names.values():
        (cache_root(env) / n).mkdir()
    deep_and_closed(cache_root(env) / names["two"])
    run(env.mgr.prune_caches())
    assert set(caches(env)) <= {names["two"]}


def test_a_run_starts_on_a_very_deep_closed_cache(env, deep_and_closed):
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    cache, lock = uvcache.open_task(env.mgr.data_dir, "demo", tid)
    os.close(lock)
    deep_and_closed(cache)

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await ended(env, r["id"])
        return r["id"]

    rid = run(go())
    assert env.sdk.clients and env.run(rid)["status"] != "failed", env.events(rid, "error")


def test_opening_a_cache_again_marks_it_as_used(env):
    mb = 1 << 20
    again, idle = cache_of(env, "T-1", mb, 100), cache_of(env, "T-2", mb, 200)
    _, lock = uvcache.open_task(env.mgr.data_dir, "demo", "T-1")
    os.close(lock)
    uvcache.prune(env.mgr.data_dir, keep={again, idle}, total_cap=mb + mb // 2)
    assert caches(env) == [again]


def test_the_end_of_a_run_prunes_what_a_missed_event_left(env):
    env.sdk.behavior = finish_behavior()
    tid, over = env.task(), env.task("Add sub()", status="done")
    left = cache_of(env, over, 10, 100)

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await ended(env, r["id"])
        await env.until(lambda: left not in caches(env), what="the cache of the finished task to go")

    run(go())
    assert caches(env) == [uvcache.name("demo", tid)]


def test_a_run_that_starts_during_a_prune_waits_for_it(env, monkeypatch):
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    cache = cache_root(env) / cache_of(env, tid, 10, 100)
    holding, go_on, real = threading.Event(), threading.Event(), uvcache.prune

    def held_prune(*args, **kw):  # patched: nothing outside can stop a prune in the middle of a removal
        fd = scratch.take(cache)
        holding.set()
        go_on.wait(30)
        if fd is not None:
            os.close(fd)
        real(*args, **kw)

    monkeypatch.setattr(uvcache, "prune", held_prune)

    async def go():
        pruning = asyncio.create_task(env.mgr.prune_caches())
        await env.until(holding.is_set)
        starting = asyncio.create_task(env.mgr.start_run("demo", "A-05", tid))
        scratches = scratch.root(env.mgr.data_dir)
        await env.until(lambda: scratches.exists() and any(scratches.iterdir()), what="the run to reach its folders")
        await env.settle()
        assert not env.sdk.clients
        go_on.set()
        await pruning
        r = await starting
        await ended(env, r["id"])
        return r["id"]

    try:
        rid = run(go())
    finally:
        go_on.set()
    assert env.sdk.clients and env.run(rid)["status"] != "failed", env.events(rid, "error")


DEFAULT_NAME, TAGGED, OTHER_TAGGED = "task-" + "a" * 16, "task-abc123-" + "b" * 16, "task-def456-" + "c" * 16


def planted(data: Path, *names: str) -> Path:
    root = data.parent / f"{data.name}-uv-cache"
    root.mkdir(mode=0o700)
    for n in names:
        (root / n).mkdir(mode=0o700)
    return root


def test_the_default_server_never_removes_the_cache_of_a_server_with_its_own_database(tmp_path):
    root = planted(tmp_path / "data", DEFAULT_NAME, TAGGED)
    uvcache.prune(tmp_path / "data", keep=set(), task_cap=0, total_cap=0)
    assert sorted(p.name for p in root.iterdir()) == [TAGGED]


def test_a_server_with_its_own_database_removes_its_own_caches_only(tmp_path):
    root = planted(tmp_path / "data", DEFAULT_NAME, TAGGED, OTHER_TAGGED)
    uvcache.prune(tmp_path / "data", keep=set(), task_cap=0, total_cap=0, tag="abc123")
    assert sorted(p.name for p in root.iterdir()) == sorted([DEFAULT_NAME, OTHER_TAGGED])


def test_the_tag_names_the_data_folder_and_a_link_to_it_is_the_same_server(tmp_path):
    home, own, other = tmp_path / ".moshpit", tmp_path / "own", tmp_path / "other"
    own.mkdir()
    (tmp_path / "link").symlink_to(own)
    (tmp_path / "home-link").symlink_to(home)
    tag = uvcache.server_tag(own, home)
    assert re.fullmatch("[0-9a-f]{6}", tag) and uvcache.server_tag(tmp_path / "link", home) == tag
    assert uvcache.server_tag(other, home) not in (tag, "")
    assert uvcache.server_tag(home, home) == "" == uvcache.server_tag(tmp_path / "home-link", home)
    assert uvcache.name("demo", "T-1", tag) == f"task-{tag}-{uvcache.name('demo', 'T-1')[5:]}"
