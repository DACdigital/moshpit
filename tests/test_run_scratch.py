"""Each run gets its own scratch folder as TMPDIR, beside the data dir. It goes when the run ends, a leftover goes at
startup, and nothing moshpit did not make is ever deleted."""

import stat
from pathlib import Path

import pytest

from moshpit.runs import scratch
from moshpit.runs.manager import RunManager
from tests.fakes import init_msg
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


def test_a_first_start_with_no_scratch_folder_yet_warns_of_nothing(env, caplog):
    restart(env)
    assert not [r for r in caplog.records if "scratch" in r.getMessage()]
    assert not scratch_root(env).exists()


def test_remove_takes_only_a_run_folder_of_the_scratch_root(env, tmp_path):
    data = env.mgr.data_dir
    mine = scratch.create(data)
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
