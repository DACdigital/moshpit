"""Brings the messages of the chat (lead_chat) to the lead: to the run that lives, or to a new one."""

import asyncio
import sqlite3
from typing import TYPE_CHECKING

from moshpit import stops
from moshpit.digest import lead_prompt
from moshpit.flow.lead_chat import ASKS, OPEN, numbers
from moshpit.marks import from_person, unmark
from moshpit.runs.manager import RunError

if TYPE_CHECKING:
    from moshpit.flow.service import FlowService

BUSY_CODES = ("TURN_RUNNING", "SEAT_PAUSED", "RUN_NOT_ACTIVE", "AGENT_BUSY")
HOW = ("The person wrote to you in the chat. Answer with moshpit_chat_answer(message_id, text): the chat shows only "
       "that, nothing else you write. If the message asks for a change of the plan or the brief, change nothing: make "
       "a card with moshpit_chat_propose first, then answer. Before Build there are no cards: point to the Discovery "
       "chat.")
REMINDER = "You ended your turn without answering this chat message. Answer it now with moshpit_chat_answer."


def _state_block(n: dict) -> str:
    tasks = ", ".join(f"{k} {v}" for k, v in n["tasks"].items()) or "none"
    return "\n".join(["The state now, from moshpit's database:", f"- phase: {n['phase']}", f"- tasks: {tasks}",
                      f"- scenarios passed: {n['scenarios']['pass']} of {n['scenarios']['total']}",
                      f"- waiting for the person: {n['waiting_for_person']}",
                      f"- stuck tasks: {', '.join(n['stuck']) or 'none'}"])


def _text(state: dict, messages: list[sqlite3.Row], intro: str = HOW) -> str:
    """What the lead reads. Only the person's words carry the person mark."""
    parts = [intro, unmark(_state_block(state))]
    parts += [f"Message {m['id']}:\n{from_person(m['text'])}" for m in messages]
    return "\n\n".join(parts)


# delivery --------------------------------------------------------------------------------------

def _undelivered(conn: sqlite3.Connection, pid: str, run_id: str | None) -> list[sqlite3.Row]:
    """The open messages the run `run_id` does not have. None: no lead runs, so none of them is with one."""
    return conn.execute(f"SELECT id, text FROM chat_message WHERE {OPEN} AND (? IS NULL OR run_id IS NOT ?)"
                        " ORDER BY rowid", (pid, ASKS, run_id, run_id)).fetchall()


def _claim(conn: sqlite3.Connection, ids: list[str], run_id: str) -> None:
    conn.executemany("UPDATE chat_message SET state = 'with_lead', run_id = ?, asks = 0 WHERE id = ? AND state != 'answered'",
                     [(run_id, i) for i in ids])
    conn.commit()


def _release(conn: sqlite3.Connection, mid: str) -> None:
    conn.execute("UPDATE chat_message SET state = 'saved', run_id = NULL WHERE id = ? AND state != 'answered'", (mid,))
    conn.commit()


def _changed(flow: "FlowService", pid: str) -> None:
    flow.bus.publish({"project_id": pid, "run_id": None, "kind": "chat"})


def _lock(flow: "FlowService", pid: str) -> asyncio.Lock:
    return flow.chat_locks.setdefault(pid, asyncio.Lock())  # one delivery at a time: a message goes to one run once


def lead_coming(flow: "FlowService", pid: str) -> bool:
    """A lead runs, waits or is starting: a saved message reaches it without the person doing anything."""
    mgr = flow.get_mgr()
    return pid in flow.chat_starting or bool(mgr.lead_runs(pid)) or mgr.lead_coming(pid)


async def deliver(flow: "FlowService", pid: str) -> None:
    """Give the lead every open message it does not have. With no lead one is started, unless a stop or a pause holds
    the project: the message stays saved until a lead runs."""
    async with _lock(flow, pid):
        with stops.by_moshpit():  # a message is not a person's start: it never lifts or passes a stop
            await _deliver(flow, pid)


async def _deliver(flow: "FlowService", pid: str) -> None:
    mgr = flow.get_mgr()
    for _ in range(flow.max_tries):
        live = mgr.lead_runs(pid)
        run = live[0][1] if live else None
        with flow.conn() as c:
            waiting = _undelivered(c, pid, run)
        if not waiting:
            return
        try:
            if run:
                await _send_each(flow, pid, run, waiting)
            elif mgr.lead_coming(pid):
                return  # a lead waits or starts: the end of its first turn brings the messages
            else:
                await _start(flow, pid, waiting)
            _changed(flow, pid)
            return
        except RunError as e:
            if e.code in stops.CODES:
                return
            if e.code not in BUSY_CODES:
                raise
            await asyncio.sleep(flow.poll_s)


async def _send_each(flow: "FlowService", pid: str, run: str, messages: list[sqlite3.Row], intro: str = HOW) -> None:
    mgr = flow.get_mgr()
    for m in messages:
        with flow.conn() as c:
            text = _text(numbers(c, mgr.data_dir, pid), [m], intro)
            if intro == HOW:
                _claim(c, [m["id"]], run)
        try:
            await mgr.send_message(pid, run, text, ref=f"chat/{m['id']}", person=None)
        except BaseException:
            if intro == HOW:
                with flow.conn() as c:
                    _release(c, m["id"])
            raise


async def _start(flow: "FlowService", pid: str, messages: list[sqlite3.Row]) -> None:
    """A fresh lead whose first prompt is the digest and the messages."""
    mgr = flow.get_mgr()
    ids = [m["id"] for m in messages]
    started = False
    flow.chat_starting.add(pid)  # from here on the page says a lead is on its way
    try:
        await flow._wait_for_keys()
        with flow.conn() as c:
            prompt = lead_prompt(c, pid, data_dir=mgr.data_dir) + "\n\n" + _text(numbers(c, mgr.data_dir, pid), messages)

        def claim(run_id: str) -> None:  # before the run's first turn: it may answer, or end, at once
            with flow.conn() as c:
                _claim(c, ids, run_id)

        started = (await mgr.start_lead(pid, prompt, on_run_id=claim))["status"] != "failed"
    finally:
        flow.chat_starting.discard(pid)
        if not started:  # refused, or failed such as with an expired login: they stay saved
            with flow.conn() as c:
                for i in ids:
                    _release(c, i)
            _changed(flow, pid)  # the page may have been told a lead was on its way


async def follow_up(flow: "FlowService", pid: str, run_id: str, remind: list[str]) -> None:
    """After a turn of the lead: remind it of what it left unanswered, and give it what it does not have yet."""
    async with _lock(flow, pid):
        with flow.conn() as c:
            rows = [r for r in c.execute(f"SELECT id, text FROM chat_message WHERE {OPEN} AND run_id = ?",
                                         (pid, ASKS, run_id)) if r["id"] in remind]
        try:
            await _send_each(flow, pid, run_id, rows, REMINDER)
        except RunError as e:
            if e.code not in BUSY_CODES:
                raise  # ended or busy: a new lead gets them
    _changed(flow, pid)
    await deliver(flow, pid)
