"""Ctrl-C while moshpit's runner has a child: it is held until the child's group is killed, then raised.

Raised wherever it lands, it can fall inside `Thread.start`, where CPython turns it into a RuntimeError, and it leaves
the child running: the child has its own session, so the terminal's Ctrl-C does not reach it."""

import os
import signal
import subprocess
import threading
from collections.abc import Iterator

import pytest

from moshpit import sandbox
from tests.waiting import until

ENV = {"PATH": "/usr/bin:/bin"}


def run(script: str, timeout: float = 20) -> sandbox.RunResult:
    return sandbox.run_host_group(["/bin/sh", "-c", script], cwd="/", env=ENV, timeout=timeout, max_output=1000)


@pytest.fixture(autouse=True)
def sigint() -> Iterator[None]:
    """The handler of a command in a terminal, whatever the test run was started with."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.fixture
def started(monkeypatch) -> Iterator[list[subprocess.Popen]]:
    """Every child the runner starts. One that a test leaves running is killed here."""
    children: list[subprocess.Popen] = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            children.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    yield children
    for child in children:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def alive(pid: int) -> bool:
    """Is any process of the group left?"""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    return True


def killed(child: subprocess.Popen) -> None:
    assert child.returncode is not None
    until(lambda: not alive(child.pid), "the child's group to be gone")  # an orphan takes a moment to be reaped


@pytest.mark.parametrize("script", ["sleep 30", "true"], ids=["running", "already-over"])
def test_an_interrupt_during_a_thread_start_is_raised_after_the_child_is_killed(started, monkeypatch, script):
    real, went_on = threading.Thread.start, []

    def start(self):
        signal.raise_signal(signal.SIGINT)
        went_on.append(True)  # the interrupt did not raise here, inside the start
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(KeyboardInterrupt):
        run(script)
    assert went_on  # it was raised by the runner, not inside a start
    killed(started[0])
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_an_interrupt_while_it_waits_kills_the_whole_group_at_once(started):
    with pytest.raises(KeyboardInterrupt):
        # neither the command nor the limit ends within the test's own time limit: only the interrupt can
        run("sleep 3600 & kill -INT $PPID; wait", timeout=3600)
    killed(started[0])
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_run_that_fails_midway_leaves_no_child(started, monkeypatch):
    def start(self):
        raise RuntimeError("FAKE can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(RuntimeError):
        run("sleep 30")
    killed(started[0])
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_an_ignored_interrupt_stays_ignored():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    assert run("kill -INT $PPID; sleep 0.2; echo done").stdout == "done\n"
    assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN


def test_a_handler_of_the_caller_stays_in_place():
    seen: list[int] = []

    def mine(signum, frame):
        seen.append(signum)

    signal.signal(signal.SIGINT, mine)
    assert run("kill -INT $PPID; sleep 0.2; echo done").stdout == "done\n"
    assert seen == [signal.SIGINT] and signal.getsignal(signal.SIGINT) is mine


def test_a_run_outside_the_main_thread_works():
    out: list[str] = []
    worker = threading.Thread(target=lambda: out.append(run("echo done").stdout))
    worker.start()
    worker.join(20)
    assert out == ["done\n"]
