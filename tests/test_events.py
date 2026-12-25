"""The in-process event bus, the SSE stream and the SSE text format, as a caller sees them.

Every test here breaks one line of events.py and goes red: a full queue drops an event without an
error, an unsubscribed queue gets nothing, the stream lets through only the events of its project
and run, it sends a keepalive comment when nothing happens, closing the stream unsubscribes it, and
sse_format gives project events no id line. No test waits a fixed amount of time: the filter is
proven by a sentinel event that must be the next chunk, the keepalive is passed short (0.05 s) and
bounded by WAIT_S from tests/waiting.py, and every other wait answers a condition there."""

import asyncio
import json

from moshpit.events import EventBus, event_stream, sse_format
from tests.waiting import WAIT_S, until_async


def _run_event(project_id: str = "p1", run_id: str = "r1", seq: int = 1, kind: str = "system") -> dict:
    return {"project_id": project_id, "run_id": run_id, "seq": seq, "kind": kind, "payload": {}}


def test_publish_to_a_full_queue_drops_the_event_without_an_error():
    """A slow reader loses events: publish does not raise, the full queue keeps exactly what it
    had, and nothing reaches the loop's exception handler."""

    async def run():
        bus = EventBus()
        errors: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        full = bus.subscribe()
        watch = bus.subscribe()
        for i in range(full.maxsize):
            full.put_nowait(i)
        bus.publish(_run_event())
        await until_async(lambda: watch.qsize() >= 1, "the watch queue gets the published event")
        assert errors == [], f"publish raised inside the loop: {errors!r}"
        assert full.qsize() == full.maxsize
        assert watch.qsize() == 1

    asyncio.run(run())


def test_an_unsubscribed_queue_gets_nothing():
    async def run():
        bus = EventBus()
        dead = bus.subscribe()
        watch = bus.subscribe()
        bus.unsubscribe(dead)
        bus.publish(_run_event())
        # The watch queue proves the publish ran: dead was subscribed first, so its callback ran
        # before the watch queue's; once the watch has the event, dead has already been decided.
        await until_async(lambda: watch.qsize() == 1, "the watch queue gets the published event")
        assert dead.empty()

    asyncio.run(run())


def test_event_stream_filters_by_project_and_run():
    """Events of another project or another run never reach the stream. Proven without time: a
    second matching event published after the two foreign ones must be the very next chunk, so
    nothing could have slipped through between them."""

    async def run():
        bus = EventBus()
        stream = event_stream(bus, "p1", run_id="r1")
        assert await stream.__anext__() == ": connected\n\n"
        match = _run_event(project_id="p1", run_id="r1", seq=1)
        sentinel = _run_event(project_id="p1", run_id="r1", seq=4)
        bus.publish(match)
        bus.publish(_run_event(project_id="p2", run_id="r1", seq=2))  # another project
        bus.publish(_run_event(project_id="p1", run_id="r2", seq=3))  # another run
        bus.publish(sentinel)
        assert await stream.__anext__() == sse_format(match)
        assert await stream.__anext__() == sse_format(sentinel)
        await stream.aclose()

    asyncio.run(run())


def test_event_stream_sends_a_keepalive():
    """No event for a while: the stream sends a comment line instead of staying silent. The
    keepalive is passed short (0.05 s) so the test never waits a real second; the WAIT_S bound only
    stops a hang."""

    async def run():
        bus = EventBus()
        stream = event_stream(bus, "p1", keepalive=0.05)
        assert await stream.__anext__() == ": connected\n\n"
        chunk = await asyncio.wait_for(stream.__anext__(), WAIT_S)
        assert chunk == ": keepalive\n\n"
        await stream.aclose()

    asyncio.run(run())


def test_event_stream_unsubscribes_when_closed():
    async def run():
        class SpyBus(EventBus):
            """Records the queues it hands out, so the test can hold the stream's own queue."""

            def __init__(self) -> None:
                super().__init__()
                self.queues: list[asyncio.Queue] = []

            def subscribe(self) -> asyncio.Queue:
                q = super().subscribe()
                self.queues.append(q)
                return q

        bus = SpyBus()
        stream = event_stream(bus, "p1")
        assert await stream.__anext__() == ": connected\n\n"
        stream_queue = bus.queues[0]
        await stream.aclose()
        watch = bus.subscribe()
        bus.publish(_run_event())
        await until_async(lambda: watch.qsize() == 1, "the watch queue gets the published event")
        assert stream_queue.empty()

    asyncio.run(run())


def test_sse_format_of_a_project_event_has_no_id_line():
    event = {"project_id": "p1", "kind": "approval", "payload": {"approval_id": "a1"}}
    lines = sse_format(event).splitlines()
    assert lines[0] == "event: approval"
    assert lines[1] == f"data: {json.dumps(event)}"
    assert not any(line.startswith("id:") for line in lines)
    # A run event keeps its id line: the two shapes differ by it and by the event name.
    run_lines = sse_format(_run_event(run_id="r9", seq=7)).splitlines()
    assert run_lines[0] == "id: r9:7"
    assert run_lines[1] == "event: run_event"