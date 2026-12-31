"""A start that fails must not leave its task in `building` with no run behind it.

Transitions covered (task state machine, see gates/tasks.py):
  ready -> building   a start takes the task            (two starts for one task: one is refused)
  building -> stuck   a start fails (queued or not)     (one test per failure point)
  building -> stuck   moshpit restarts, queued start lost
  building -> stuck   an immediate start fails after its run row exists
  stuck -> ready      the retry; a later start works
Not moved: a task in review or with another agent; a user stop before the first event; a launch that died before its
run row and a restart (known gap).
A crash after the agent spoke is not a failed start: the task stays building (positive control).
"""

import asyncio

import pytest

from moshpit import db
from moshpit.gates import tasks as gate_tasks
from moshpit.runs.manager import RunError
from tests.fakes import init_msg, result_msg, text_msg
from tests.run_env import Env
from tests.waiting import WAIT_S


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.conn.execute("UPDATE project SET max_parallel_agents = 1")
    e.conn.commit()
    yield e
    e.close()


def hang_behavior():
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)
    return behavior


def finish_behavior():
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("working")
        await client.options.mcp_servers["moshpit"]["tools"].done("all done", ["abc123"])
        yield result_msg()
    return behavior


def task_row(env, tid):
    return env.q("SELECT * FROM task WHERE project_id='demo' AND id=?", tid)[0]


def status_notes(env, tid):
    import json
    return [json.loads(r["detail"]) for r in env.q(
        "SELECT detail FROM audit_event WHERE project_id='demo' AND object_id=? AND action='changed task status'"
        " ORDER BY rowid", tid)]


async def queue_behind_holder(env, tid, agent="A-05"):
    """A-06 holds the only slot; `agent` is queued for `tid`."""
    env.sdk.behavior = hang_behavior()
    await env.mgr.start_run("demo", "A-06", env.task("holder"))
    queued = await env.mgr.start_run("demo", agent, tid)
    assert queued["state"] == "queued" and task_row(env, tid)["status"] == "building"


async def free_the_slot(env, holder_run="A-06.1"):
    await env.mgr.stop("demo", holder_run)
    await env.until(lambda: not env.mgr.live and not env.mgr.queue and not env.mgr._launching, what="drained")
    await env.settle()


def assert_failed_start(env, tid, rid, agent, reason):
    t = task_row(env, tid)
    assert t["status"] == "stuck", t["status"]
    notes = [n for n in status_notes(env, tid) if n["to"] == "stuck"]
    assert notes and reason in (notes[-1]["note"] or "")  # the reason is on the task's history
    r = env.run(rid)
    assert r["status"] == "failed" and r["exit_reason"] in ("start", "crashed") and r["ended_at"]
    assert env.agent(agent)["status"] == "failed"
    assert not env.mgr.live and not env.mgr.queue and env.mgr._launching == 0  # the slot is free


async def later_start_works(env, tid, agent):
    gate_tasks.transition(env.conn, env.bus, "demo", tid, "ready", actor_id="t")  # the retry
    env.sdk.behavior = finish_behavior()
    r = await env.mgr.start_run("demo", agent, tid)
    assert r["state"] in ("running", "queued")
    await env.until(lambda: env.run(r["id"])["status"] == "finished", what="finished")
    assert task_row(env, tid)["status"] == "review"  # the worker called its done tool


# one test per failure point of a queued start -------------------------------------------------

def test_failure_before_connect_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        def boom(*a, **k):
            raise RuntimeError("seat lookup exploded")

        real = env.mgr._seat
        monkeypatch.setattr(env.mgr, "_seat", boom)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "RuntimeError")
        monkeypatch.setattr(env.mgr, "_seat", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_connect_raising_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        async def refuse(spec):
            raise ConnectionError("CLI wrapper refused the connection")

        real = env.mgr.adapter.start
        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "ConnectionError")
        monkeypatch.setattr(env.mgr.adapter, "start", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_failure_after_connect_before_the_first_message_frees_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        real = env.mgr.adapter.events

        async def silent_death(handle):
            raise OSError("stream closed before the first message")
            yield  # pragma: no cover

        monkeypatch.setattr(env.mgr.adapter, "events", silent_death)
        await free_the_slot(env)
        assert_failed_start(env, tid, "A-05.1", "A-05", "OSError")
        monkeypatch.setattr(env.mgr.adapter, "events", real)
        await later_start_works(env, tid, "A-05")

    run(go())


def test_slot_is_released_while_the_start_fails_and_the_next_queued_run_starts(env, monkeypatch):
    t1, t2 = env.task("first"), env.task("second")

    async def go():
        await queue_behind_holder(env, t1, "A-05")
        await env.mgr.start_run("demo", "A-04", t2)  # queued behind the first
        real = env.mgr.adapter.start
        calls = []

        async def flaky(spec):
            calls.append(spec.agent_id)
            if spec.agent_id == "A-05":
                raise ConnectionError("refused")
            return await real(spec)

        monkeypatch.setattr(env.mgr.adapter, "start", flaky)
        env.sdk.behavior = hang_behavior()
        await env.mgr.stop("demo", "A-06.1")
        await env.until(lambda: any(lv.agent_id == "A-04" for lv in env.mgr.live.values()), what="A-04 live")
        await env.until(lambda: len(calls) == 2 and env.mgr._launching == 0, what="both starts tried")
        assert calls == ["A-05", "A-04"]
        assert task_row(env, t1)["status"] == "stuck" and task_row(env, t2)["status"] == "building"
        await env.mgr.stop_all()

    run(go())


def test_the_database_write_lock_is_not_held_while_the_start_fails(env, monkeypatch):
    """A second connection can write while the failing start is awaiting the adapter."""
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        wrote = []

        async def refuse(spec):
            other = env.mgr._db()
            with other as c:
                c.execute("UPDATE project SET share = share WHERE id = 'demo'")
                c.commit()
            wrote.append(True)
            raise ConnectionError("refused")

        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        assert wrote and task_row(env, tid)["status"] == "stuck"

    run(go())


# immediate (not queued) start -------------------------------------------------------------------

def test_an_immediate_start_that_raises_gives_the_task_back(env, monkeypatch):
    tid = env.task()

    async def go():
        def boom(*a, **k):
            raise RuntimeError("exploded")

        monkeypatch.setattr(env.mgr, "_seat", boom)
        with pytest.raises(RuntimeError):
            await env.mgr.start_run("demo", "A-05", tid)
        assert task_row(env, tid)["status"] == "ready"  # nothing ran, the same as a refused start

    run(go())


# positive control and edge cases ---------------------------------------------------------------

def test_a_crash_after_the_first_message_is_not_a_failed_start(env, monkeypatch):
    tid = env.task()

    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("died mid-run")
        yield  # pragma: no cover

    async def go():
        env.sdk.behavior = behavior
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] == "failed", what="failed")
        assert task_row(env, tid)["status"] == "building"  # a started run keeps its task, as before

    run(go())


def test_a_start_failing_after_the_run_row_exists_still_ends_the_run(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        real = env.mgr._set_agent

        def boom(pid, agent_id, **fields):
            if agent_id == "A-05" and fields.get("status") == "starting" and fields.get("step") is None:
                raise RuntimeError("agent row write failed")  # after the run row was written
            return real(pid, agent_id, **fields)

        monkeypatch.setattr(env.mgr, "_set_agent", boom)
        await free_the_slot(env)
        r = env.run("A-05.1")
        assert r["status"] == "failed" and task_row(env, tid)["status"] == "stuck"
        assert "A-05.1" not in [k[1] for k in env.mgr.live]

    run(go())


def test_a_failed_reviewer_start_on_a_task_without_a_role_is_stuck(env, monkeypatch):
    """Such a task is not in review, so the reviewer takes it like any other agent."""
    tid = env.task()

    async def refuse(spec):
        raise ConnectionError("refused")

    monkeypatch.setattr(env.mgr.adapter, "start", refuse)

    async def go():
        await env.mgr.start_run("demo", "A-07", tid)
        await env.until(lambda: not env.mgr.live and not env.mgr._launching, what="the start failed")

    run(go())
    assert task_row(env, tid)["status"] == "stuck" and task_row(env, tid)["agent_id"] == "A-07"


def test_an_immediate_start_failing_after_the_run_row_exists_sticks_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        real = env.mgr._set_agent

        def boom(pid, agent_id, **fields):
            if agent_id == "A-05" and fields.get("status") == "starting" and fields.get("step") is None:
                raise RuntimeError("agent row write failed")  # after the run row was written
            return real(pid, agent_id, **fields)

        monkeypatch.setattr(env.mgr, "_set_agent", boom)
        with pytest.raises(RuntimeError):
            await env.mgr.start_run("demo", "A-05", tid)
        r = env.run("A-05.1")
        assert r["status"] == "failed" and r["ended_at"]
        assert task_row(env, tid)["status"] == "stuck"
        assert not env.mgr.live and not env.mgr.queue and env.mgr._launching == 0
        assert not env.mgr._launching_tasks

    run(go())


@pytest.mark.parametrize("status, agent, expected", [
    ("review", "A-05", ("review", "A-05")),  # the task reached review meanwhile
    ("building", "A-04", ("building", "A-04")),  # another agent took the task meanwhile
])
def test_stick_task_leaves_a_task_that_moved_on(env, status, agent, expected):
    tid = env.task()
    env.conn.execute("UPDATE task SET status = ?, agent_id = ? WHERE project_id='demo' AND id=?", (status, agent, tid))
    env.conn.commit()
    with env.mgr._db() as c:
        assert env.mgr._stick_task(c, "demo", tid, "A-05", "boom") is None
        c.commit()
    t = task_row(env, tid)
    assert (t["status"], t["agent_id"]) == expected


def test_stick_task_moves_a_building_task_of_the_same_agent(env):
    """Positive control for the two cases above."""
    tid = env.task(status="building")
    env.conn.execute("UPDATE task SET agent_id = 'A-05' WHERE project_id='demo' AND id=?", (tid,))
    env.conn.commit()
    with env.mgr._db() as c:
        assert env.mgr._stick_task(c, "demo", tid, "A-05", "boom")
        c.commit()
    assert task_row(env, tid)["status"] == "stuck"


def test_fail_start_takes_the_write_lock_before_it_reads(env):
    """A second connection holds the write lock and writes the run row. A failure recorded without the lock would
    have read 'no row' first and then inserted a second one."""
    import threading
    tid = env.task(status="building")
    env.conn.execute("UPDATE task SET agent_id = 'A-05' WHERE project_id='demo' AND id=?", (tid,))
    env.conn.commit()
    entry = env.mgr._entry("demo", "A-05", "A-05.1", "p", {"id": tid}, False, env.agent("A-05"))
    other = db.connect(env.db_path)
    other.execute("BEGIN IMMEDIATE")
    other.execute(
        "INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at) VALUES"
        " ('demo','A-05.1','u1','A-05','build','running','2000-01-01','2000-01-01')")
    errors: list[BaseException] = []

    started = threading.Event()

    def work():
        started.set()
        try:
            env.mgr._fail_start(entry, "start", "boom")
        except BaseException as ex:  # noqa: BLE001
            errors.append(ex)

    th = threading.Thread(target=work)
    th.start()
    assert started.wait(10)  # the writer is running; the open write transaction above keeps it from finishing
    assert th.is_alive()  # waiting for the lock, not writing around it
    assert task_row(env, tid)["status"] == "building"
    other.commit()
    other.close()
    th.join(WAIT_S)  # the usual wait (tests/waiting.py)
    assert not th.is_alive() and not errors, errors
    rows = env.q("SELECT status, exit_reason FROM run WHERE project_id='demo' AND id='A-05.1'")
    assert rows == [{"status": "failed", "exit_reason": "start"}]
    assert task_row(env, tid)["status"] == "stuck"


def test_a_user_stop_before_the_first_event_does_not_stick_the_task(env, monkeypatch):
    tid = env.task()

    async def go():
        stopped = asyncio.Event()

        async def silent(handle):
            await stopped.wait()  # the stream ends after the stop without a single event
            return
            yield  # pragma: no cover

        monkeypatch.setattr(env.mgr.adapter, "events", silent)
        await env.mgr.start_run("demo", "A-05", tid)
        await env.mgr.stop("demo", "A-05.1")
        stopped.set()
        await env.until(lambda: not env.mgr.live, what="ended")
        await env.settle()
        r = env.run("A-05.1")
        assert r["status"] == "interrupted"
        assert r["exit_reason"] != "crashed", r
        assert task_row(env, tid)["status"] == "building"  # a stop is the user's choice, the task is theirs

    run(go())


def test_a_failure_reason_has_the_message_without_paths_or_secrets(env, monkeypatch):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        async def refuse(spec):
            raise ConnectionError("cannot open /home/someone/.config/x with sk-ant-abcdefghij0123456789 now")

        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        note = [n for n in status_notes(env, tid) if n["to"] == "stuck"][-1]["note"]
        assert "ConnectionError" in note and "cannot open" in note
        assert "/home/someone" not in note and "sk-ant" not in note and len(note) < 260

    run(go())


LEAKY = "cannot open /tmp/x/y with sk-ant-FAKEabcdefghijklmnopqrstu and token ghp_FAKEabcdefghijklmnopqrstuvwx"


def assert_scrubbed_everywhere(env, tid, rid, agent, step_has_reason=True):
    """The scrubbed reason is on the task note, the run_event error and the agent step: no raw message anywhere."""
    import json
    note = [n for n in status_notes(env, tid) if n["to"] == "stuck"][-1]["note"]
    events = [json.loads(r["payload"]) for r in env.q(
        "SELECT payload FROM run_event WHERE project_id='demo' AND run_id=? AND kind='error'", rid)]
    assert events, "the failed start left no error event"
    places = {"note": note, "event": json.dumps(events), "step": env.agent(agent)["step"] or ""}
    for name, text in places.items():
        assert "ConnectionError" in text or (name == "step" and not step_has_reason), (name, text)
        for secret in ("/tmp/x", "sk-ant", "ghp_", "FAKEabc"):
            assert secret not in text, (name, secret, text)


def leaky_start(env, monkeypatch):
    async def refuse(spec):
        raise ConnectionError(LEAKY)

    monkeypatch.setattr(env.mgr.adapter, "start", refuse)


def leaky_after_run_row(env, monkeypatch):
    real = env.mgr._set_agent

    def boom(pid, agent_id, **fields):
        if agent_id == "A-05" and fields.get("status") == "starting" and fields.get("step") is None:
            raise ConnectionError(LEAKY)  # after the run row was written: the `_fail_start` path
        return real(pid, agent_id, **fields)

    monkeypatch.setattr(env.mgr, "_set_agent", boom)


@pytest.mark.parametrize("how", ["queued_adapter", "queued_run_row", "immediate_adapter", "immediate_run_row"])
def test_a_start_failure_is_scrubbed_in_the_note_the_event_and_the_agent_step(env, monkeypatch, how):
    tid = env.task()

    async def go():
        fail = leaky_start if how.endswith("adapter") else leaky_after_run_row
        if how.startswith("queued"):
            await queue_behind_holder(env, tid)
            fail(env, monkeypatch)
            await free_the_slot(env)
        elif how == "immediate_adapter":  # the driver records the crash: start_run itself returns
            fail(env, monkeypatch)
            r = await env.mgr.start_run("demo", "A-05", tid)
            await env.until(lambda: env.run(r["id"])["status"] == "failed", what="failed")
            await env.settle()
        else:
            fail(env, monkeypatch)
            with pytest.raises(ConnectionError):
                await env.mgr.start_run("demo", "A-05", tid)
        assert task_row(env, tid)["status"] == "stuck"
        # only `_fail_start` writes a reason to the agent step; a driver crash leaves the step alone (nothing to leak)
        assert_scrubbed_everywhere(env, tid, "A-05.1", "A-05", step_has_reason=how.endswith("run_row"))

    run(go())


def test_a_launch_that_failed_does_not_stop_a_later_start(env, monkeypatch):
    tid = env.task()

    async def go():
        real = env.mgr._set_agent
        leaky_after_run_row(env, monkeypatch)
        with pytest.raises(ConnectionError):
            await env.mgr.start_run("demo", "A-05", tid)
        assert task_row(env, tid)["status"] == "stuck" and not env.mgr.live
        monkeypatch.setattr(env.mgr, "_set_agent", real)
        gate_tasks.transition(env.conn, env.bus, "demo", tid, "ready", actor_id="t")  # the retry, as the API does it
        env.sdk.behavior = hang_behavior()
        r = await env.mgr.start_run("demo", "A-05", tid)
        assert r["state"] == "running"
        assert [x["id"] for x in env.q("SELECT id FROM run WHERE project_id='demo' AND status='running'")] == [r["id"]]
        await env.mgr.stop_all()

    run(go())


@pytest.mark.parametrize("text, kept, gone", [
    ("boom sk-ant-abcdefghijklmnopqrstuvwxyz tail", "tail", "sk-ant"),  # no digit
    ("boom ghp_abcdefghijklmnopqrstuvwxyz tail", "tail", "ghp_"),
    ("boom ABCDEFGHIJKLMNOPQRSTUVWXYZ tail", "tail", "ABCDEFGHIJ"),  # 26 characters, no digit
    ("boom sk-shortkey1 tail", "tail", "sk-shortkey1"),  # `sk-` with 8 token characters
    ("boom ghp_x gho_y github_pat_z glpat-q xoxb-w tail", "tail", "github_pat_"),
    ("see /usr/lib/python3/x.py and /var/log/y", "see <path> and <path>", "/usr"),
    ("first line\nsecond line has sk-ant-abcdefghijklmnopqrstuvwxyz", "first line", "second"),
    ("ConnectionError: AbCdEfGhIjKlMnOpQrStUvWxYz0123456789: x", "ConnectionError", "AbCdEfGhIj"),  # only the leading name
    ("bad key AKIAIOSFODNN7EXAMPLE: denied", "denied", "AKIAIOSFODNN7EXAMPLE"),
    ("bad ref 0123456789abcdef0123456789abcdef01234567: gone", "gone", "0123456789abcdef"),  # a 40-hex sha
    ("ConnectionError: boom sk-ant-FAKEabcdefghijklmnopqrstu tail", "ConnectionError: boom", "sk-ant"),
])
def test_short_reason_scrubs_tokens_and_paths(text, kept, gone):
    from moshpit.runs.manager import _short_reason
    out = _short_reason(text)
    assert kept in out and gone not in out, out
    assert len(_short_reason("x " * 300)) <= 200


@pytest.mark.parametrize("text, kept, gone", [
    ("AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEf: denied", "denied", "AbCdEfGhIj"),  # 32 letters before ": ", not an exception name
    ("ConnectionError: x", "ConnectionError: x", "<secret>"),
    ("json.decoder.JSONDecodeError: x", "json.decoder.JSONDecodeError: x", "<secret>"),
    ("OSError: x", "OSError: x", "<secret>"),
    ("AbcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzError: x", "x", "Abcdefghijklmnopqrstuvwxyzabc"),  # over 40
    ("Token0123456789abcdefghijkl: denied", "denied", "Token0123456789"),  # no exception suffix
    ("boom SK-ABCDEFGH12345 tail", "tail", "SK-ABCDEFGH12345"),
    ("boom GHP_abc tail", "tail", "GHP_abc"),
    ("boom Github_Pat_abc tail", "tail", "Github_Pat_abc"),
])
def test_short_reason_spares_only_a_name_that_looks_like_an_exception_and_ignores_prefix_case(text, kept, gone):
    from moshpit.runs.manager import _short_reason
    out = _short_reason(text)
    assert kept in out and gone not in out, out


def test_short_reason_keeps_short_sk_words_and_scrubs_real_keys():
    from moshpit.runs.manager import _short_reason
    assert _short_reason("import sk-learn failed for sk-test and risk-free") == \
        "import sk-learn failed for sk-test and risk-free"
    assert "sk-ant" not in _short_reason("key sk-ant-FAKEabcdefghijklmnopqrstu bad")
    assert "sk-12345678" not in _short_reason("key sk-12345678 bad")


def test_a_launch_cancelled_midway_leaves_the_counter_at_zero(env, monkeypatch):
    from types import SimpleNamespace
    e = SimpleNamespace(project_id="demo", task_id="T-1", kept_note=None)  # the except path reads it: nothing claimed

    async def go():
        started = asyncio.Event()

        async def inner(entry):
            started.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(env.mgr, "_launch_inner", inner)
        t = asyncio.ensure_future(env.mgr._launch(e))
        await started.wait()
        assert env.mgr._launching_tasks == {("demo", "T-1"): 1}
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert env.mgr._launching_tasks == {}

    run(go())


def test_short_reason_leaves_normal_english_alone():
    from moshpit.runs.manager import _short_reason
    s = "ConnectionError: the connection to the server was refused while reading the configuration"
    assert _short_reason(s) == s
    assert _short_reason("it is a skill, a ghost and a glpat of nothing") == "it is a skill, a ghost and a glpat of nothing"


def test_overlapping_launches_for_one_task_keep_it_marked_until_the_last_ends(env, monkeypatch):
    """`_launching_tasks` counts launches: the first to end must not clear the mark of one still going."""
    from types import SimpleNamespace
    key = ("demo", "T-1")
    e1, e2 = (SimpleNamespace(project_id="demo", task_id="T-1") for _ in range(2))

    async def go():
        gates = {id(e1): asyncio.Event(), id(e2): asyncio.Event()}

        async def inner(e):
            await gates[id(e)].wait()

        monkeypatch.setattr(env.mgr, "_launch_inner", inner)
        t1, t2 = asyncio.ensure_future(env.mgr._launch(e1)), asyncio.ensure_future(env.mgr._launch(e2))
        await asyncio.sleep(0)
        assert key in env.mgr._launching_tasks
        gates[id(e1)].set()
        await t1
        assert key in env.mgr._launching_tasks  # e2 is still launching
        gates[id(e2)].set()
        await t2
        assert key not in env.mgr._launching_tasks and not env.mgr._launching_tasks

    run(go())


@pytest.mark.parametrize("change, expected", [
    ("status = 'cancelled'", ("cancelled", "A-05")),  # the task moved on
    ("agent_id = 'A-04'", ("building", "A-04")),  # another agent took the task meanwhile
])
def test_a_task_that_moved_on_is_not_pulled_back_to_stuck(env, monkeypatch, change, expected):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)

        async def refuse(spec):
            env.conn.execute(f"UPDATE task SET {change} WHERE project_id='demo' AND id=?", (tid,))
            env.conn.commit()
            raise ConnectionError("refused")

        monkeypatch.setattr(env.mgr.adapter, "start", refuse)
        await free_the_slot(env)
        t = task_row(env, tid)
        assert (t["status"], t["agent_id"]) == expected
        assert env.run("A-05.1")["status"] == "failed"  # the failure itself is still recorded

    run(go())


def test_two_starts_for_one_task_are_refused(env):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid, "A-05")
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-04", tid)
        assert e.value.status == 409 and e.value.code == "TASK_BUSY"
        assert task_row(env, tid)["agent_id"] == "A-05"
        assert [q["agent_id"] for q in env.mgr.queued()] == ["A-05"]
        await env.mgr.stop_all()

    run(go())


def test_a_start_for_a_task_with_a_running_run_is_refused(env):
    tid = env.task()

    async def go():
        env.sdk.behavior = hang_behavior()
        await env.mgr.start_run("demo", "A-05", tid)
        assert env.mgr.live and not env.mgr.queue
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-04", tid)
        assert e.value.status == 409 and e.value.code == "TASK_BUSY"
        assert env.q("SELECT id FROM run WHERE project_id='demo' AND agent_id='A-04'") == []
        assert task_row(env, tid)["agent_id"] == "A-05"
        await env.mgr.stop_all()

    run(go())


def test_a_start_for_a_task_that_is_mid_launch_is_refused(env, monkeypatch):
    """The entry is in neither the queue nor `live` while the seat check runs."""
    tid = env.task()

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()
        real = env.mgr.adapter.check

        async def slow_check(seat):
            entered.set()
            await release.wait()
            return await real(seat)

        monkeypatch.setattr(env.mgr.adapter, "check", slow_check)
        env.sdk.behavior = hang_behavior()
        first = asyncio.ensure_future(env.mgr.start_run("demo", "A-05", tid))
        await entered.wait()
        assert not env.mgr.live and not env.mgr.queue
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-04", tid)
        assert e.value.status == 409 and e.value.code == "TASK_BUSY"
        release.set()
        await first
        assert [r["agent_id"] for r in env.q("SELECT agent_id FROM run WHERE project_id='demo'")] == ["A-05"]
        assert task_row(env, tid)["agent_id"] == "A-05"
        await env.mgr.stop_all()

    run(go())


# restart ----------------------------------------------------------------------------------------

def test_restart_leaves_a_task_whose_immediate_launch_died_before_its_run_row(env):
    """Known gap, pinned: nothing marks such a launch (no queued step, no run row), so recover cannot tell it from a
    task that is building for a person. The task stays building; a person moves it."""
    tid = env.task(status="building")
    env.conn.execute("UPDATE task SET agent_id = 'A-05' WHERE project_id='demo' AND id=?", (tid,))
    env.conn.execute("UPDATE agent SET task_id = ? WHERE project_id='demo' AND id='A-05'", (tid,))
    env.conn.commit()
    env.mgr.recover()
    assert task_row(env, tid)["status"] == "building"


def test_restart_with_a_lost_queued_start_moves_the_task_out_of_building(env):
    tid = env.task()

    async def go():
        await queue_behind_holder(env, tid)
        # the process dies here: the queue is memory only; the next start runs recover on the same DB
        env.mgr.live.clear()
        env.mgr.queue.clear()
        env.mgr.recover()

    run(go())
    t = task_row(env, tid)
    assert t["status"] == "stuck"
    assert "restart" in (status_notes(env, tid)[-1]["note"] or "")
    assert env.agent("A-05")["status"] != "starting"
    assert task_row(env, "T-2")["status"] == "building"  # the holder's run did start: resumable, left alone


def test_restart_keeps_a_building_task_whose_run_was_interrupted(env):
    """Positive control: a run that really started is resumable, so its task stays building."""
    tid = env.task()

    async def go():
        env.sdk.behavior = hang_behavior()
        await env.mgr.start_run("demo", "A-05", tid)
        env.mgr.live.clear()
        env.mgr.recover()

    run(go())
    assert task_row(env, tid)["status"] == "building"
