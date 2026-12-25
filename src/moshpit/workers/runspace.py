"""A run's processes live in one PID namespace that moshpit makes with bubblewrap: when the namespace's first process
ends, the kernel ends every other one, however it was started. The CLI's own sandbox runs inside it.

`cli_env.sh` starts the CLI this way when `ENV` names bubblewrap. `--die-with-parent` ends the namespace when the
moshpit server dies. `Space` ends it with a run, and is sure of it: it holds a pidfd of the first process, which
becomes readable only when the kernel has ended all the others.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import select
import shutil
import signal
import sys
from pathlib import Path
from typing import Any

from moshpit.safe_read import ReadError, read_text_safe

ENV = "MOSHPIT_CHILD_NS"  # for cli_env.sh, never passed to the CLI
END_S = 30.0  # how long the kernel may take to end the processes; more means one is stuck in the kernel
NOT_ENDED_REASON = "not_ended"  # the exit reason of such a run: it failed, and no review follows
NOT_ENDED = ("a process of an earlier run in this folder could not be ended, so nothing new starts there: end it, or "
             "restart the computer")
# By number: the Python that uv installs has no os.pidfd_open. The numbers are the same on x86_64 and arm64.
_PIDFD_SEND_SIGNAL, _PIDFD_OPEN = 424, 434


def _syscall(number: int, *args: int | None) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    out = libc.syscall(number, *args)
    if out < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return out


def launcher() -> str | None:
    """The bubblewrap that makes the namespace of a run. None where no run starts anyway: not Linux, or no bwrap."""
    found = shutil.which("bwrap") if sys.platform == "linux" else None
    return os.path.abspath(found) if found else None


class Space:
    def __init__(self, first: int):
        self._first = first  # a pidfd: it names this process and no later one with the same number

    @classmethod
    def of(cls, client: Any) -> Space | None:
        """The namespace of a connected SDK client; None for a client with no process of its own (a test fake)."""
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if process is None:
            return None
        outer = process.pid
        try:
            first = int(read_text_safe(Path(f"/proc/{outer}/task/{outer}/children")).split()[0])
            return cls(_syscall(_PIDFD_OPEN, first, 0))
        except (OSError, ReadError, IndexError):
            raise RuntimeError("the processes of the run cannot be held together, so it does not start: check that "
                               "bubblewrap works here (README, \"Linux sandbox\")") from None

    async def end(self, wait_s: float = END_S) -> bool:
        """Kill every process of the namespace and wait until they are gone. False: something could not be ended."""
        with contextlib.suppress(ProcessLookupError):
            _syscall(_PIDFD_SEND_SIGNAL, self._first, signal.SIGKILL, None, 0)

        def gone() -> bool:
            waiter = select.poll()
            waiter.register(self._first, select.POLLIN)
            return bool(waiter.poll(wait_s * 1000))

        ended = await asyncio.to_thread(gone)
        if ended:
            os.close(self._first)
        return ended
