"""A run's background commands end with the run: when `stop` returns, no process of the run is left. Real CLI, real
bubblewrap and socat, a fake model: these tests fail, and do not skip, on a machine without the sandbox tools."""

import asyncio
import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import ClaudeSDKClient

from moshpit.workers import claude, runspace
from moshpit.workers.base import Decision, RunSpec, Seat, SessionRef
from moshpit.workers.claude import ClaudeAdapter, resolve_cli, stage_wrapper
from tests import fake_claude_api
from tests.conftest import init_repo
from tests.flow_env import GOOD_ADD, PLAN, builder, commit_in
from tests.waiting import WAIT_S, hold_open, until, until_async

# A command that stays: in a session of its own, so no signal to the CLI's process group reaches it.
STAYS = {"command": "sh stays.sh", "run_in_background": True}
SCRIPT = "setsid sleep 600 >/dev/null 2>&1 &\nsleep 600\n"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


@pytest.fixture
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


@pytest.fixture
def disk(_real_cli):
    """Outside /dev: the CLI's sandbox gives no write access there."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        yield Path(folder).resolve()


def processes(work: Path) -> dict[int, str]:
    """The processes on this host whose working folder is in `work`, as (pid: command line). Every process of a run
    starts there, the CLI and its sandbox too."""
    found = {}
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            if Path(os.readlink(d / "cwd")).is_relative_to(work):
                found[int(d.name)] = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")[:120]
    return found


def cli_pids(work: Path) -> list[int]:
    """The CLI itself: the child of the first process of the run's namespace. (Some of its helpers are the same program.)"""
    found = []
    for pid in processes(work):
        with contextlib.suppress(OSError):
            parent = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]
            if (os.readlink(f"/proc/{pid}/exe") == resolve_cli()
                    and b"\0--dev-bind\0/\0/\0" in Path(f"/proc/{parent}/cmdline").read_bytes()):
                found.append(pid)
    return found


class Run:
    """One run of the real CLI in its own project folder. The CLI's tool calls are `calls`."""

    def __init__(self, disk: Path, name: str = "one", calls=None, mode: str = "build"):
        self.disk, self.mode = disk, mode
        self.work = disk / name
        init_repo(self.work)
        (self.work / "stays.sh").write_text(SCRIPT)
        self.calls = calls if calls is not None else [("Bash", STAYS)]
        self.name = name
        self.seen: list = []
        self.spec: RunSpec

    async def __aenter__(self):
        (self.disk / "config").mkdir(exist_ok=True)
        stage_wrapper(self.disk / "data")
        self._api = fake_claude_api.serve(self.calls)
        self.api = self._api.__enter__()
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp")
        env = self.api.env | {"TMPDIR": self._tmp.name, "CLAUDE_CODE_TMPDIR": self._tmp.name}
        self.adapter = ClaudeAdapter(lambda options: ClaudeSDKClient(options))
        self.spec = RunSpec(
            run_id=self.name, agent_id="a", workdir=str(self.work), system_append="", model="haiku", mode=self.mode,
            prompt="go", allowed_tools=["Bash"], seat=Seat("test", str(self.disk / "config")), env=env,
            main_checkout=False, repo=str(self.work))
        self.handle = await self.adapter.start(self.spec)
        self.reading = asyncio.create_task(self._read())
        return self

    async def resume(self):
        """The next run of the same session, after this one ended."""
        await self.reading
        self.seen.clear()
        self.handle = await self.adapter.resume(SessionRef(self.handle.session_id, str(self.work)),
                                                replace(self.spec, run_id=f"{self.name}-again", prompt="again"))
        self.reading = asyncio.create_task(self._read())

    async def _read(self):
        async for event in self.adapter.events(self.handle):
            self.seen.append(event.kind)
            if event.kind == "permission_request":
                await self.adapter.answer(self.handle, event.data["request_id"], Decision(True))

    async def turn_over(self):
        await until_async(lambda: "turn_end" in self.seen, "the end of the turn", 90)

    async def background_is_up(self):
        """The detached `sleep` and the script's own are both listed: a process may be listed a moment after the line
        that starts it."""
        await until_async(lambda: list(processes(self.work).values()).count("sleep 600 ") >= 2, "the background command",
                          90, observe=lambda: (self.api.results, processes(self.work)))

    async def stop(self):
        await self.adapter.stop(self.handle)

    async def __aexit__(self, *exc):
        with contextlib.suppress(Exception):
            await self.adapter.stop(self.handle)
        if reading := getattr(self, "reading", None):  # none when the start itself failed
            reading.cancel()
        for pid in processes(self.work):  # a test that failed leaves nothing on the host
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        self._api.__exit__(*exc)
        self._tmp.cleanup()


def test_nothing_of_a_run_is_left_when_its_stop_returns(disk):
    """The end of a turn, a handoff, a stop by a person and a server stop all end a run with this one call."""
    async def go():
        async with Run(disk) as run:
            await run.turn_over()
            await run.background_is_up()
            await run.stop()
            assert processes(run.work) == {}
            await until_async(lambda: "finished" in run.seen, "finished")

    asyncio.run(go())


def test_a_read_only_run_is_held_the_same_way(disk):
    async def go():
        async with Run(disk, calls=[("Bash", {"command": "ls"})], mode="plan") as run:
            await run.turn_over()
            assert any("--unshare-pid" in line for line in processes(run.work).values())
            await run.stop()
            assert processes(run.work) == {}

    asyncio.run(go())


def test_a_stop_in_the_middle_of_a_turn_leaves_nothing(disk):
    async def go():
        async with Run(disk, calls=[("Bash", STAYS), ("Bash", {"command": "sh stays.sh"})]) as run:
            await run.background_is_up()
            await run.stop()
            assert processes(run.work) == {}

    asyncio.run(go())


@pytest.mark.parametrize("sent", [signal.SIGSTOP, signal.SIGKILL], ids=["hung", "killed"])
def test_nothing_is_left_when_the_cli_hangs_or_is_killed(disk, sent):
    async def go():
        async with Run(disk) as run:
            await run.turn_over()
            await run.background_is_up()
            [cli] = cli_pids(run.work)
            os.kill(cli, sent)
            await run.stop()
            assert processes(run.work) == {}

    asyncio.run(go())


def test_a_second_run_at_the_same_time_stays_alive(disk):
    async def go():
        async with Run(disk, "one") as one, Run(disk, "two") as two:
            for run in (one, two):
                await run.turn_over()
                await run.background_is_up()
            before = processes(two.work)
            await one.stop()
            assert processes(one.work) == {}
            assert processes(two.work).keys() >= {p for p, line in before.items() if "sleep" in line}
            assert cli_pids(two.work)

    asyncio.run(go())


def test_two_runs_at_the_same_time_both_finish_and_resume(disk):
    """Inside its namespace each CLI has the same process id; their sessions must not mix."""
    async def go():
        async with Run(disk, "one") as one, Run(disk, "two") as two:
            for run in (one, two):
                await run.turn_over()
                await run.background_is_up()
            await asyncio.gather(one.stop(), two.stop())
            before = {run.name: len(run.api.bodies) for run in (one, two)}
            await asyncio.gather(one.resume(), two.resume())
            for run, other in ((one, two), (two, one)):
                await run.turn_over()
                history = str(run.api.bodies[before[run.name]:])
                assert "toolu_fake_0" in history  # the earlier turn came back with the session
                assert str(other.work) not in history
                await run.stop()
                assert processes(run.work) == {}

    asyncio.run(go())


def test_a_command_of_the_run_cannot_signal_the_process_that_holds_the_run(disk):
    """The run's processes are in a namespace that moshpit made; a command is in the CLI's sandbox inside it, so no
    process id of the host means anything there."""
    probe = f"kill -0 {os.getpid()} 2>/dev/null; echo $? > seen; ls /proc | grep -c '^[0-9]' >> seen"

    async def go():
        async with Run(disk, calls=[("Bash", {"command": probe})]) as run:
            await run.turn_over()
            answered, count = (run.work / "seen").read_text().split()
            assert answered != "0" and int(count) < 20

    asyncio.run(go())


def test_nothing_is_left_when_the_server_is_killed(disk):
    server = f"""
import asyncio, sys
from pathlib import Path
from types import SimpleNamespace
from tests.test_run_processes import Run, claude, resolve_cli
claude.resolve_cli = resolve_cli

async def go():
    async with Run(Path({str(disk)!r})) as run:
        await run.turn_over()
        await run.background_is_up()
        print("up", flush=True)
        await asyncio.sleep(600)

asyncio.run(go())
"""
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen([sys.executable, "-c", server], cwd=root, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline() == "up\n"
        assert processes(disk / "one")
    finally:
        proc.kill()
        proc.wait()

    async def gone():
        await until_async(lambda: not processes(disk / "one"), "every process of the run to end",
                          observe=lambda: processes(disk / "one"))

    try:
        asyncio.run(gone())
    finally:
        for pid in processes(disk / "one"):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def test_a_run_whose_processes_cannot_be_found_does_not_start():
    with subprocess.Popen(["sleep", "60"]) as childless:
        client = SimpleNamespace(_transport=SimpleNamespace(_process=childless))
        try:
            with pytest.raises(RuntimeError, match="does not start"):
                runspace.Space.of(client)
        finally:
            childless.kill()


def test_a_failed_pidfd_call_raises():
    gone = subprocess.Popen(["true"])
    gone.wait()
    with pytest.raises(ProcessLookupError):
        runspace._syscall(runspace._PIDFD_OPEN, gone.pid, 0)


def test_the_end_of_a_run_says_no_while_a_process_is_left(monkeypatch):
    with subprocess.Popen(["sleep", "60"]) as alive:
        try:
            held = [runspace._syscall(runspace._PIDFD_OPEN, alive.pid, 0) for _ in range(2)]
            monkeypatch.setattr(runspace, "_syscall", lambda *args: 0)  # the kill does nothing

            async def go():
                return await runspace.Space(*held).end(0.01)

            assert asyncio.run(go()) is False
        finally:
            alive.kill()


# Stands for the CLI. Under it a chain of detached processes: each starts the next and leaves at once, so whatever a
# stop looks at is already gone and a newer one has started. All of them hold one file lock. The chain ends by itself
# on `halt`, or after a bounded number of steps.
RELAY = """
import fcntl, os, signal, sys
here = sys.argv[1]
held = open(here + "/held", "w")
fcntl.flock(held, fcntl.LOCK_EX)
if os.fork() == 0:
    os.setsid()
    for step in range(100_000):
        if os.fork():
            os._exit(0)
        if step == 50:
            open(here + "/going", "w").close()
        if os.path.exists(here + "/halt"):
            break
    os._exit(0)
signal.pause()
"""


def _free(path: Path) -> bool:
    """No process holds the lock on `path`."""
    with path.open() as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def test_a_process_that_starts_during_the_stop_is_ended_too(tmp_path):
    cli = tmp_path / "cli"
    cli.write_text(f"#!{sys.executable}\n{RELAY}")
    cli.chmod(0o700)
    env = {"PATH": os.environ["PATH"], "MOSHPIT_CHILD_CLI": str(cli), "MOSHPIT_CHILD_KEEP": "PATH",
           "MOSHPIT_CHILD_NS": str(runspace.launcher())}
    with subprocess.Popen(["/bin/sh", stage_wrapper(tmp_path / "data"), str(tmp_path)], env=env, cwd=tmp_path) as proc:
        try:
            until(lambda: (tmp_path / "going").exists(), "the chain")
            space = runspace.Space.of(SimpleNamespace(_transport=SimpleNamespace(_process=proc)))
            assert not _free(tmp_path / "held")

            async def stop():
                return await space.end()

            assert asyncio.run(stop()) is True
            assert _free(tmp_path / "held")
        finally:
            (tmp_path / "halt").touch()
            proc.kill()


# A process that cannot be ended (stuck in the kernel) cannot be made here: the holder of the run stands in for one.


class _Stuck:
    released = False

    async def end(self, wait_s: float = 0) -> bool:
        return _Stuck.released


def test_a_run_that_cannot_be_ended_fails_gets_no_review_and_holds_its_folder(build_flow, monkeypatch):
    f = build_flow
    _Stuck.released = False
    reviewed = []

    async def reviewer(client, text, tools):
        reviewed.append(text)
        await tools.review_report("approve", "fine", [])

    monkeypatch.setattr(runspace.Space, "of", classmethod(
        lambda cls, client: _Stuck() if "/.worktrees/" in str(client.options.cwd) else None))
    f.script.on["reviewer"] = reviewer
    taken: list = []  # the branch is taken over from the task folder before a push, a check or a review

    def take_over(*args):  # counted only once the run has failed: its own start takes over, as every start does
        if f.sql("SELECT 1 FROM run WHERE exit_reason = 'not_ended'"):
            taken.append(args)

    monkeypatch.setattr(f.c.app.state.flow, "_take_over", take_over)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    run = f.sql("SELECT status, exit_reason FROM run WHERE exit_reason = 'not_ended'")
    assert run == [{"status": "failed", "exit_reason": "not_ended"}] and not reviewed
    f.until(lambda: [t for role, t in f.script.calls if role == "lead" and "could not be ended" in t], "the lead")
    f.ok(f.post(f"/tasks/{tid}/retry-review"))  # nothing new starts in the folder while the process is alive
    f.wait_task(tid, "stuck")
    assert not reviewed and not taken
    _Stuck.released = True
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    f.until(lambda: reviewed, "the review")


def test_a_held_folder_also_holds_its_reviewers_folder(disk, monkeypatch):
    _Stuck.released = False
    monkeypatch.setattr(runspace.Space, "of", classmethod(lambda cls, client: _Stuck()))

    async def go():
        async with Run(disk, calls=[("Bash", {"command": "ls"})]) as run:
            await run.turn_over()
            await run.stop()
            beside = disk / f"{run.work.name}.review"
            beside.mkdir()
            with pytest.raises(RuntimeError, match="could not be ended"):
                await run.adapter.start(replace(run.spec, run_id="rev", workdir=str(beside)))

    asyncio.run(go())


def test_the_holder_of_the_namespace_is_gone_too_when_the_stop_returns(disk):
    """The bubblewrap that made the namespace is outside it and leaves on its own, a moment later. Held still here, so
    that the moment does not pass."""
    async def go():
        async with Run(disk) as run:
            await run.turn_over()
            await run.background_is_up()
            [holder] = [pid for pid, line in processes(run.work).items()
                        if "--unshare-pid" in line and os.getpid() == _parent(pid)]
            os.kill(holder, signal.SIGSTOP)
            await run.stop()
            assert processes(run.work) == {}

    asyncio.run(go())


def _parent(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])


def test_a_cli_that_hangs_in_the_middle_of_a_turn_is_still_stopped(disk):
    async def go():
        async with Run(disk, calls=[("Bash", STAYS), ("Bash", {"command": "sh stays.sh"})]) as run:
            await run.background_is_up()
            [cli] = cli_pids(run.work)
            os.kill(cli, signal.SIGSTOP)
            await asyncio.wait_for(run.stop(), 30)  # without a limit of its own the interrupt takes a minute
            assert processes(run.work) == {}

    asyncio.run(go())


def test_the_cli_is_ended_when_its_processes_cannot_be_held(disk, monkeypatch):
    def refuse(cls, client):
        raise RuntimeError("cannot be held")

    monkeypatch.setattr(runspace.Space, "of", classmethod(refuse))

    async def go():
        run = Run(disk)
        try:
            with pytest.raises(RuntimeError, match="cannot be held"):
                await run.__aenter__()
            # no namespace is held to wait on here: the rest of it ends a moment after the CLI
            await until_async(lambda: not processes(run.work), "the CLI and its sandbox to end", 10,
                              observe=lambda: processes(run.work))
        finally:
            await run.__aexit__(None, None, None)

    asyncio.run(go())


def test_a_builder_that_said_done_gets_time_to_finish_before_it_is_stopped(build_flow, monkeypatch):
    f = build_flow
    flow = f.c.app.state.flow
    asked, seen = [], []
    real_stop = ClaudeAdapter.stop

    async def stop(self, handle, reason="stopped"):
        asked.append(reason)
        await real_stop(self, handle, reason)

    async def works_on(client, text, tools):
        if text.startswith("Task"):
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
            before = dict(flow.inflight)
            asked.clear()  # the planner's run ended with a stop of its own
            await tools.done("implemented", [])
            # The step after done waits for this run in its first turn of the loop: a stop with no wait is asked there.
            await until_async(lambda: flow.inflight, "the step after done has begun")
            seen.append((before, list(asked)))

    monkeypatch.setattr(ClaudeAdapter, "stop", stop)
    flow.wait_run_s = WAIT_S
    f.script.on["backend-dev"] = works_on
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["results"], "the checks")
    assert seen == [({}, [])]  # no step of the task before done, and no stop while the builder was still in its turn


@pytest.mark.parametrize("stop_works", [True, False], ids=["stopped", "cannot be stopped"])
def test_no_check_starts_while_the_builder_that_said_done_is_live(build_flow, monkeypatch, stop_works):
    f = build_flow
    release = threading.Event()

    async def goes_on(client, text, tools):
        if text.startswith("Task"):
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
            await tools.done("implemented", [])
            await hold_open(release)

    f.c.app.state.flow.wait_run_s = 1.0
    f.script.on["backend-dev"] = goes_on
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    if not stop_works:
        async def nothing(self, handle, reason="stopped"):
            return None

        monkeypatch.setattr(ClaudeAdapter, "stop", nothing)
    try:
        if not stop_works:
            f.wait_task(tid, "stuck")
            assert not f.get(f"/tasks/{tid}/checks").json()["results"]
            monkeypatch.undo()
            return
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["results"], "the checks")
        assert f.sql("SELECT status FROM run WHERE agent_id = 'A-05'") == [{"status": "finished"}]
    finally:
        release.set()
