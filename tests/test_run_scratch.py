"""Each run gets its own scratch folder as TMPDIR, beside the data dir. It goes when the run ends, a leftover goes at
startup, and nothing moshpit did not make is ever deleted."""

import contextlib
import os
import stat
from pathlib import Path

import pytest

from moshpit import db
from moshpit.runs import scratch
from moshpit.runs.manager import RunManager
from moshpit.workers.base import RunSpec
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable
from tests.fakes import FakeSDK, init_msg
from tests.run_env import Env
from tests.test_runs import finish_behavior, hang_behavior, run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def scratch_root(env) -> Path:
    d = env.mgr.data_dir.resolve()
    return d.parent / f"{d.name}-scratch"


def leftovers(env) -> list[str]:
    root = scratch_root(env)
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def restart(env) -> RunManager:
    mgr = RunManager(env.db_path, env.bus, env.mgr.adapter, env.gate, env.mgr.data_dir)
    mgr.recover()
    return mgr


def writing(seen: dict, then):
    """A worker that puts files in its TMPDIR, a read-only folder among them, and goes on as `then`."""
    async def behavior(client, text):
        tmp = Path(client.options.env["TMPDIR"])
        locked = tmp / "cache" / "locked"
        locked.mkdir(parents=True)
        (locked / "f").write_text("x")
        locked.chmod(0o500)
        seen.update(tmp=tmp, mode=stat.S_IMODE(tmp.stat().st_mode), env=client.options.env,
                    sandbox=client.options.sandbox)
        async for msg in then(client, text):
            yield msg
    return behavior


async def crash_behavior(client, text):
    yield init_msg()
    raise RuntimeError("boom")


@pytest.mark.parametrize("how", ["finished", "failed", "stopped"])
def test_a_run_has_its_own_scratch_and_it_goes_at_run_end(env, how):
    seen: dict = {}
    then = {"finished": finish_behavior(), "failed": crash_behavior, "stopped": hang_behavior()}[how]
    env.sdk.behavior = writing(seen, then)
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        if how == "stopped":
            await env.until(lambda: "tmp" in seen)
            await env.mgr.stop("demo", r["id"])
        await env.until(lambda: env.run(r["id"])["status"] != "running" and not leftovers(env))

    run(go())
    tmp = seen["tmp"]
    assert tmp.parent == scratch_root(env) and seen["mode"] == 0o700
    assert seen["env"]["CLAUDE_CODE_TMPDIR"] == str(tmp)
    assert not tmp.exists()
    assert env.run("A-05.1")["status"] == {"finished": "finished", "failed": "failed", "stopped": "interrupted"}[how]


def test_the_sandbox_lets_a_run_reach_only_its_own_scratch(env):
    seen: dict = {}
    env.sdk.behavior = writing(seen, hang_behavior())
    one, two = env.task(), env.task("Add sub()")

    async def go():
        await env.mgr.start_run("demo", "A-05", one)
        await env.until(lambda: "tmp" in seen)
        first = dict(seen)
        seen.clear()
        await env.mgr.start_run("demo", "A-06", two)
        await env.until(lambda: "tmp" in seen)
        await env.mgr.kill_all()
        await env.until(lambda: not leftovers(env))
        return first

    first = run(go())
    for run_seen, other in ((first, seen), (seen, first)):
        own, theirs, rules = str(run_seen["tmp"]), str(other["tmp"]), run_seen["sandbox"]["filesystem"]
        assert theirs != own and str(scratch_root(env)) in rules["denyRead"]
        for opened in (rules["allowWrite"], rules["allowRead"]):
            assert own in opened and theirs not in opened


def test_a_leftover_is_removed_at_startup_and_nothing_else(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    root = scratch_root(env)
    root.mkdir(parents=True, mode=0o700)
    left = root / "run-crashed1"
    left.mkdir()
    (left / "file").write_text("x")
    (left / "link").symlink_to(outside)
    (root / "run-alink").symlink_to(outside)
    (root / "run-afile").write_text("not a folder")
    (root / "notes").mkdir()

    restart(env)

    assert leftovers(env) == ["notes", "run-afile", "run-alink"]
    assert (outside / "keep").read_text() == "keep"


@pytest.mark.parametrize("name, fits", [("x" * 69, True), ("x" * 70, False), ("\u00e9" * 35, False)])
def test_the_adapter_starts_no_sandboxed_run_with_too_long_a_tmpdir(tmp_path, name, fits):
    sdk = FakeSDK()
    spec = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="go", system_append="", model="haiku",
                   mode="build", scratch=f"/s/{name}")  # 3 bytes and the name: 72 is the most

    async def go():
        await ClaudeAdapter(sdk).start(spec)

    if fits:
        run(go())
        assert sdk.clients
    else:
        with pytest.raises(SandboxUnavailable, match="too long"):
            run(go())
        assert not sdk.clients


def test_a_data_dir_with_too_long_a_path_fails_the_run_and_says_why(env, tmp_path):
    env.mgr.adapter.max_scratch_bytes = len(str(scratch_root(env)))
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running" and not leftovers(env))

    run(go())
    assert env.run("A-05.1")["status"] == "failed" and not env.sdk.clients
    said = " ".join(e["message"] for e in env.events("A-05.1", "error"))
    assert "too long" in said and "shorter" in said and str(tmp_path) not in said


def test_the_start_of_a_second_server_keeps_the_folders_of_live_runs(env, tmp_path):
    seen: dict = {}
    env.sdk.behavior = writing(seen, hang_behavior())
    tid = env.task()
    other_db = tmp_path / "other" / "other.db"
    db.init_db(other_db)

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: "tmp" in seen)
        dead = scratch_root(env) / "run-crashed1"
        dead.mkdir()
        RunManager(other_db, env.bus, env.mgr.adapter, env.gate, env.mgr.data_dir).recover()
        assert seen["tmp"].is_dir() and not dead.exists()
        await env.mgr.kill_all()
        await env.until(lambda: not leftovers(env))

    run(go())


def test_the_folder_goes_also_when_the_end_of_the_run_raises(env, monkeypatch):
    seen: dict = {}
    env.sdk.behavior = writing(seen, finish_behavior())
    publish = env.bus.publish

    def broken(event):
        if event.get("kind") == "agent" and event["fields"].get("status") == "done" and event["fields"].get("ended_at"):
            raise ValueError("boom")
        publish(event)

    monkeypatch.setattr(env.bus, "publish", broken)
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: "tmp" in seen and not leftovers(env))

    run(go())


def test_a_leftover_an_agent_closed_is_removed_at_startup(env):
    root = scratch_root(env)
    root.mkdir(parents=True, mode=0o700)
    (root / "run-closed01" / "sub").mkdir(parents=True)
    (root / "run-closed01").chmod(0o000)

    restart(env)

    assert leftovers(env) == []


@pytest.mark.parametrize("name", ["notes", "new-abc12345"])
def test_the_start_sweep_leaves_a_folder_that_is_not_a_run_folder_as_it_is(env, name):
    # `new-` is a folder that a run is still making: the sweep of another server must not lock it.
    other = scratch_root(env) / name
    other.parent.mkdir(parents=True, mode=0o700)
    (other / "sub").mkdir(parents=True)
    (other / "sub").chmod(0o500)
    other.chmod(0o000)

    restart(env)

    assert stat.S_IMODE(other.stat().st_mode) == 0o000
    other.chmod(0o700)
    assert stat.S_IMODE((other / "sub").stat().st_mode) == 0o500
    (other / "sub").chmod(0o700)


def test_the_start_sweep_does_not_follow_a_link_with_a_run_name(env, tmp_path, caplog):
    (tmp_path / "outside").mkdir()
    scratch_root(env).mkdir(parents=True, mode=0o700)
    (scratch_root(env) / "run-alink").symlink_to(tmp_path / "outside")

    restart(env)

    assert leftovers(env) == ["run-alink"]
    assert not [r for r in caplog.records if "scratch" in r.getMessage()]  # not even locked and then refused


def test_no_folder_lock_stays_open_after_a_run(env):
    seen: dict = {}
    env.sdk.behavior = writing(seen, finish_behavior())
    tid = env.task()

    def held() -> list[str]:
        paths = []
        for fd in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):
                paths.append(os.readlink(f"/proc/self/fd/{fd}"))
        return [p for p in paths if p.startswith(str(scratch_root(env)))]

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        # The lock is closed after the folder is gone, so wait for the lock and not only for the folder.
        await env.until(lambda: "tmp" in seen and not leftovers(env) and not held(), what="the folder lock to close")

    run(go())


@pytest.mark.parametrize("why", ["root not private", "another user"])
def test_remove_deletes_nothing_when_the_root_is_not_ours(env, monkeypatch, why):
    mine, lock = scratch.create(env.mgr.data_dir)
    if why == "another user":
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    else:
        scratch_root(env).chmod(0o755)

    scratch.remove(env.mgr.data_dir, mine)

    assert mine.is_dir()
    os.close(lock)


def test_unlock_changes_nothing_behind_a_link(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o500)
    (tmp_path / "link").symlink_to(target)

    with pytest.raises(OSError):
        scratch.unlock(tmp_path / "link")

    assert stat.S_IMODE(target.stat().st_mode) == 0o500
    target.chmod(0o700)


def test_a_folder_that_cannot_be_made_says_what_to_do_and_no_path(tmp_path):
    with pytest.raises(RuntimeError) as e:
        scratch.create(tmp_path / "missing" / "data")
    assert "scratch" in str(e.value) and "writable" in str(e.value) and str(tmp_path) not in str(e.value)


def test_a_first_start_with_no_scratch_folder_yet_warns_of_nothing(env, caplog):
    restart(env)
    assert not [r for r in caplog.records if "scratch" in r.getMessage()]
    assert not scratch_root(env).exists()


def test_remove_takes_only_a_run_folder_of_the_scratch_root(env, tmp_path):
    data = env.mgr.data_dir
    mine, lock = scratch.create(data)
    os.close(lock)
    root = scratch_root(env)
    (root / "notes").mkdir()
    outside = tmp_path / "run-outside"
    outside.mkdir()
    for p in (outside, root, root / "notes", mine / ".." / "notes"):
        scratch.remove(data, p)
        assert p.is_dir()

    closed = tmp_path / "closed"
    closed.mkdir()
    (closed / "keep").write_text("keep")
    closed.chmod(0o500)
    (mine / "locked").mkdir()
    (mine / "locked" / "link").symlink_to(closed)
    (mine / "locked").chmod(0o500)
    scratch.remove(data, mine)
    assert not mine.exists()
    assert (closed / "keep").read_text() == "keep" and stat.S_IMODE(closed.stat().st_mode) == 0o500
    closed.chmod(0o700)  # or the test's own temporary folder cannot be removed


@pytest.mark.parametrize("bad", ["symlink", "open"])
def test_a_scratch_root_that_is_not_private_is_left_alone_and_no_run_starts(env, tmp_path, bad):
    outside = tmp_path / "outside"
    (outside / "run-theirs").mkdir(parents=True)
    root = scratch_root(env)
    root.parent.mkdir(parents=True, exist_ok=True)
    if bad == "symlink":
        outside.chmod(0o700)
        root.symlink_to(outside)
    else:
        root.mkdir()
        root.chmod(0o755)
        (root / "run-theirs").mkdir()
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running")

    restart(env)
    run(go())
    assert (root / "run-theirs").is_dir()
    assert env.run("A-05.1")["status"] == "failed"
    assert not env.sdk.clients
    said = " ".join(e["message"] for e in env.events("A-05.1", "error"))
    assert "scratch folder" in said and str(tmp_path) not in said
