"""In-process pub/sub for run events, plus the append helper and the SSE stream."""

import asyncio
import json
import sqlite3
import threading
from typing import AsyncIterator

from moshpit.db import dumps, new_uid, now

KINDS = ("system", "assistant", "tool_call", "tool_result", "usage", "rate_limit",
         "permission_request", "question", "turn_end", "error")


class EventBus:
    """Fan-out to asyncio queues. publish() is safe to call from any thread."""

    def __init__(self) -> None:
        self._subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._lock = threading.Lock()

    def subscribe(self) -> asyncio.Queue:
        """Call from inside the event loop that will read the queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        with self._lock:
            self._subs.append((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs = [(loop, s) for loop, s in self._subs if s is not q]

    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for loop, q in subs:
            loop.call_soon_threadsafe(_put, q, event)


def _put(q: asyncio.Queue, event: dict) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass  # a slow reader loses events; the log in the database is complete


def append_run_event(conn: sqlite3.Connection, bus: EventBus | None, project_id: str, run_id: str,
                     kind: str, payload: dict | None = None) -> dict:
    """Store one run event (seq +1 per run) and publish it."""
    if kind not in KINDS:
        raise ValueError(f"unknown run event kind: {kind}")
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM run_event WHERE project_id = ? AND run_id = ?",
        (project_id, run_id),
    ).fetchone()["n"]
    ts = now()
    conn.execute(
        "INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (project_id, run_id, seq, new_uid(), ts, kind, dumps(payload or {}), ts),
    )
    conn.commit()
    event = {"project_id": project_id, "run_id": run_id, "seq": seq, "ts": ts, "kind": kind,
             "payload": payload or {}}
    if bus:
        bus.publish(event)
    return event


def sse_format(event: dict) -> str:
    if "seq" not in event:  # project events (approval, task, agent, brief, design, ...), not run events
        return f"event: {event['kind']}\ndata: {json.dumps(event)}\n\n"
    return f"id: {event['run_id']}:{event['seq']}\nevent: run_event\ndata: {json.dumps(event)}\n\n"


async def event_stream(bus: EventBus, project_id: str, run_id: str | None = None,
                       keepalive: float = 15.0) -> AsyncIterator[str]:
    """SSE text chunks for matching events. Sends a comment line every `keepalive` seconds."""
    q = bus.subscribe()
    try:
        yield ": connected\n\n"
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=keepalive)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if ev["project_id"] == project_id and (run_id is None or ev.get("run_id") == run_id):
                yield sse_format(ev)
    finally:
        bus.unsubscribe(q)
