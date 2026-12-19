"""The one runner for project commands: test, merge check, setup, acceptance, mobile check, deps and render.

Agents write the code these commands run, so nothing else in moshpit starts it. Every call site gives the runner its
command from moshpit's stored project config (or committed main), never from the worktree's project.yaml.
A guard test (tests/test_project_command_guard.py) fails when another module runs `shell=True` or a project command.
"""

import os
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_OUTPUT = 4_000_000  # bytes per stream
KINDS = ("test", "merge_check", "setup", "acceptance", "mobile", "deps", "render")


@dataclass
class RunResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    limit: str | None = None  # "timeout" or "output" when moshpit killed the command, else None
    reason: str = ""          # the user-visible why of a limit or a refusal

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    @property
    def timed_out(self) -> bool:
        return self.limit == "timeout"

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.limit is None


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


class _Capture(threading.Thread):
    """Reads one pipe up to a byte cap. Over the cap it sets `over` and keeps draining without keeping."""

    def __init__(self, pipe, cap: int, over: threading.Event):
        super().__init__(daemon=True)
        self.pipe, self.cap, self.over, self.size = pipe, cap, over, 0
        self.buf: list[bytes] = []

    def run(self) -> None:
        try:
            for chunk in iter(lambda: self.pipe.read1(65536), b""):
                room = self.cap - self.size
                if room > 0:
                    self.buf.append(chunk[:room])
                    self.size += min(len(chunk), room)
                if len(chunk) > room:
                    self.over.set()
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        return b"".join(self.buf).decode(errors="replace")


def _run_group(argv: Sequence[str], *, cwd, env: Mapping[str, str] | None, timeout: float, max_output: int,
               term_grace: float = 0, input_devnull: bool = True) -> RunResult:
    """Run `argv` in its own session and process group. At the timeout or output cap the whole group is killed."""
    proc = subprocess.Popen(list(argv), cwd=cwd, env=None if env is None else dict(env),
                            stdin=subprocess.DEVNULL if input_devnull else None, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    over = threading.Event()
    readers = [_Capture(proc.stdout, max_output, over), _Capture(proc.stderr, max_output, over)]
    for r in readers:
        r.start()
    limit = None
    waiter = threading.Thread(target=proc.wait, daemon=True)
    waiter.start()
    end = timeout
    step = 0.05
    waited = 0.0
    while waiter.is_alive():
        waiter.join(step)
        waited += step
        if over.is_set():
            limit = "output"
            break
        if waited >= end:
            limit = "timeout"
            break
    if term_grace:  # SIGTERM first, so a process that can exit cleanly does
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=term_grace)
        except subprocess.TimeoutExpired:
            pass
    _kill_group(proc.pid)  # at a limit, or to stop helpers the leader left behind (they would hold the pipes)
    proc.wait()
    for r in readers:
        r.join(2)  # a child that escaped the group may hold the pipe open: do not wait for it
    reason = {"timeout": f"timed out after {int(timeout)}s",
              "output": f"output over {max_output} bytes", None: ""}[limit]
    return RunResult(None if limit else proc.returncode, readers[0].text(), readers[1].text(), limit, reason)


def run_project_command(cmd: str | Sequence[str], *, kind: str, cwd: Path | str, timeout: float,
                        max_output: int = DEFAULT_MAX_OUTPUT, env: Mapping[str, str] | None = None,
                        term_grace: float = 0) -> RunResult:
    """Run one project command. `cmd` is a shell string or an argv list; `kind` is one of KINDS. Blocking: call it
    from a thread. The result carries the exit code (None when moshpit killed it), both streams, and which limit was
    hit."""
    if kind not in KINDS:
        raise ValueError(f"unknown project command kind: {kind}")
    argv = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
    return _run_group(argv, cwd=cwd, env=env if env is not None else os.environ, timeout=timeout,
                      max_output=max_output, term_grace=term_grace)


def spawn_group(cmd: str, *, cwd, stdout, env: Mapping[str, str] | None = None) -> subprocess.Popen:
    """Start a long-running shell command in its own process group (for code that is already inside the sandbox:
    the mobile check driver starts the app with it)."""
    return subprocess.Popen(cmd, shell=True, cwd=cwd, env=None if env is None else dict(env),
                            stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, start_new_session=True)
