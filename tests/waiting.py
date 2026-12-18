"""The one way tests wait for something that happens in the background.

Wait for the condition, never for a fixed time. The limit is a time, not a count of tries: on a loaded machine one
poll can take long. The limit is generous so a slow machine passes; a test that is merely slow is fine, a test that
waits for a condition that never comes fails with the last value it saw.
"""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

WAIT_S = float(os.environ.get("MOSHPIT_TEST_WAIT_S", "30"))
POLL_S = 0.01


def _timeout(what: str, wait_s: float, seen: Any) -> AssertionError:
    text = repr(seen)
    if len(text) > 400:
        text = text[:400] + "..."
    return AssertionError(f"timed out after {wait_s:.0f}s: {what}; last value: {text}")


def until(cond: Callable[[], Any], what: str = "condition", wait_s: float | None = None, *,
          observe: Callable[[], Any] | None = None, every: float = POLL_S) -> Any:
    """Poll until `cond()` is truthy and return that value. On timeout the error says `what` and the last value:
    what `cond` returned, or what `observe()` returns when it is given (use it when `cond` only answers yes or no)."""
    limit = WAIT_S if wait_s is None else wait_s
    end = time.monotonic() + limit
    while True:
        last = cond()
        if last:
            return last
        if time.monotonic() > end:
            raise _timeout(what, limit, observe() if observe else last)
        time.sleep(every)


async def hold_open(release: Any, wait_s: float | None = None) -> None:
    """A fake agent turn that stays live until the test sets `release` (a threading.Event, so the test thread can
    set it). A turn of fixed length would end early on a slow machine, before the test looked at it."""
    limit = WAIT_S if wait_s is None else wait_s
    end = time.monotonic() + limit
    while not release.is_set() and time.monotonic() < end:
        await asyncio.sleep(POLL_S)


async def until_async(cond: Callable[[], Any | Awaitable[Any]], what: str = "condition", wait_s: float | None = None, *,
                      observe: Callable[[], Any] | None = None, every: float = POLL_S / 2) -> Any:
    """`until` for tests on an event loop: it sleeps with `asyncio.sleep`, so the code under test keeps running."""
    limit = WAIT_S if wait_s is None else wait_s
    end = time.monotonic() + limit
    while True:
        last = cond()
        if asyncio.iscoroutine(last):
            last = await last
        if last:
            return last
        if time.monotonic() > end:
            raise _timeout(what, limit, observe() if observe else last)
        await asyncio.sleep(every)
