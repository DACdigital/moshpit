"""The standing chat between the person and the lead. A message is saved before anything is done with it, and it is
not tied to a run, so it can be written when no agent runs and is still there after a restart.

States of a message of the person: `saved` (no lead has it), `with_lead` (run_id has it), `answered`. `asks` counts
the turns of that run which ended with it and no answer: after 1 the lead is reminded, after ASKS it is left alone and
the page says so. A message goes to every new lead run until it is answered or left alone."""

import asyncio
import json
import sqlite3

from moshpit import audit, db, stops
from moshpit.marks import from_person, unmark
from moshpit.runs.manager import RunError

MAX_TEXT = 20_000
PAGE_LIMIT = 200
ASKS = 2  # turns without an answer: one reminder, then the page says there is none
BUSY_CODES = ("TURN_RUNNING", "SEAT_PAUSED", "RUN_NOT_ACTIVE", "AGENT_BUSY")
_COLUMNS = "id, who, text, created_at AS at, reply_to, state, run_id, asks, numbers"
_OPEN = "project_id = ? AND who = 'person' AND state != 'answered' AND asks < ?"
HOW = ("The person wrote to you in the chat. Answer with moshpit_chat_answer(message_id, text): the chat shows only "
       "that, nothing else you write.")
REMINDER = "You ended your turn without answering this chat message. Answer it now with moshpit_chat_answer."


def _message(row: sqlite3.Row) -> dict:
    out = dict(row)
    out["no_answer"] = out.pop("asks") >= ASKS and out["state"] != "answered"
    out["numbers"] = json.loads(out["numbers"]) if out["numbers"] else None
    return out


def add(conn: sqlite3.Connection, pid: str, who: str, text: str, reply_to: str | None = None,
        numbers: dict | None = None) -> dict:
    """Save a message of the `person` or of the `lead`. Only a person's message has a delivery state.
    The caller commits."""
    mid = db.new_uid()
    conn.execute("INSERT INTO chat_message (id, project_id, who, text, created_at, reply_to, state, numbers)"
                 " VALUES (?,?,?,?,?,?,?,?)", (mid, pid, who, text, db.now(), reply_to,
                                               "saved" if who == "person" else None,
                                               json.dumps(numbers) if numbers else None))
    return _message(conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE id = ?", (mid,)).fetchone())


def send(conn: sqlite3.Connection, pid: str, text: str, actor_id: str) -> dict:
    """A message the person wrote on moshpit's page. The audit keeps its length, not its words. The caller commits."""
    message = add(conn, pid, "person", text)
    audit.record(conn, pid, "sent chat message", "chat_message", message["id"], {"chars": len(text)}, actor_id=actor_id)
    return message


def newest(conn: sqlite3.Connection, pid: str, limit: int = PAGE_LIMIT) -> list[dict]:
    """The newest `limit` messages, oldest first."""
    rows = conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE project_id = ? ORDER BY rowid DESC LIMIT ?",
                        (pid, limit)).fetchall()
    return [_message(r) for r in reversed(rows)]


def older_from_person(conn: sqlite3.Connection, pid: str, shown: list[dict]) -> int:
    """How many messages of the person are not among `shown`."""
    total = conn.execute("SELECT COUNT(*) FROM chat_message WHERE project_id = ? AND who = 'person'", (pid,)).fetchone()[0]
    return total - sum(m["who"] == "person" for m in shown)


# the state the lead answers from --------------------------------------------------------------

def numbers(conn: sqlite3.Connection, data_dir, pid: str) -> dict:
    """The state of the project from moshpit's own database: the lead gets it with a message, and the page shows it
    under the answer."""
    from moshpit.flow import roadmap_view  # lazy: it imports the routes, which import this module

    phases = roadmap_view.build(conn, data_dir, pid)["phases"]
    return {
        "phase": conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0],
        "tasks": {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM task WHERE project_id = ? GROUP BY status", (pid,))},
        "scenarios": {"pass": sum(p["progress"]["scenarios_pass"] for p in phases),
                      "total": sum(p["progress"]["scenarios_total"] for p in phases)},
        "waiting_for_person": conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = ? AND status = 'open'"
                                           " AND mode != 'lead'", (pid,)).fetchone()[0],
        "stuck": [r[0] for r in conn.execute("SELECT id FROM task WHERE project_id = ? AND status = 'stuck'"
                                             " ORDER BY rowid", (pid,))],
    }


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

def _undelivered(conn, pid: str, run_id: str | None) -> list[sqlite3.Row]:
    """The open messages the run `run_id` does not have. None: no lead runs, so none of them is with one."""
    return conn.execute(f"SELECT id, text FROM chat_message WHERE {_OPEN} AND run_id IS NOT ? ORDER BY rowid",
                        (pid, ASKS, run_id)).fetchall() if run_id else conn.execute(
        f"SELECT id, text FROM chat_message WHERE {_OPEN} ORDER BY rowid", (pid, ASKS)).fetchall()


def _claim(conn, ids: list[str], run_id: str) -> None:
    conn.executemany("UPDATE chat_message SET state = 'with_lead', run_id = ?, asks = 0 WHERE id = ? AND state != 'answered'",
                     [(run_id, i) for i in ids])
    conn.commit()


def _release(conn, mid: str) -> None:
    conn.execute("UPDATE chat_message SET state = 'saved', run_id = NULL WHERE id = ? AND state != 'answered'", (mid,))
    conn.commit()


def _changed(flow, pid: str) -> None:
    flow.bus.publish({"project_id": pid, "run_id": None, "kind": "chat"})


def _lock(flow, pid: str) -> asyncio.Lock:
    return flow.chat_locks.setdefault(pid, asyncio.Lock())  # one delivery at a time: a message goes to one run once


async def deliver(flow, pid: str) -> None:
    """Give the lead every open message it does not have. With no lead one is started, unless a stop or a pause holds
    the project: the message stays saved until a lead runs."""
    async with _lock(flow, pid):
        with stops.by_moshpit():  # a message is not a person's start: it never lifts or passes a stop
            await _deliver(flow, pid)


async def _deliver(flow, pid: str) -> None:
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
            elif any(e["agent_id"] in mgr.lead_agents(pid) for e in mgr.queued(pid)):
                return  # a lead waits for a place: the end of its first turn brings the messages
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


async def _send_each(flow, pid: str, run: str, messages: list[sqlite3.Row], intro: str = HOW) -> None:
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


async def _start(flow, pid: str, messages: list[sqlite3.Row]) -> None:
    """A fresh lead whose first prompt is the digest and the messages."""
    from moshpit.digest import lead_prompt  # lazy: the digest imports this module

    mgr = flow.get_mgr()
    await flow._wait_for_keys()
    with flow.conn() as c:
        prompt = lead_prompt(c, pid, data_dir=mgr.data_dir) + "\n\n" + _text(numbers(c, mgr.data_dir, pid), messages)
    run = await mgr.start_lead(pid, prompt)
    if run["status"] != "failed":  # failed, such as an expired login: they stay saved
        with flow.conn() as c:
            _claim(c, [m["id"] for m in messages], run["id"])


def turn_ended(conn: sqlite3.Connection, pid: str, run_id: str, queued: set[str]) -> list[str]:
    """A turn of the lead ended: count it for each message the run has had and not answered. `queued`: the refs still
    waiting to go out. Returns the ids to remind the lead of. The caller commits."""
    rows = [r for r in conn.execute(f"SELECT id, asks FROM chat_message WHERE {_OPEN} AND run_id = ? ORDER BY rowid",
                                    (pid, ASKS, run_id)) if f"chat/{r['id']}" not in queued]
    conn.executemany("UPDATE chat_message SET asks = asks + 1 WHERE id = ?", [(r["id"],) for r in rows])
    return [r["id"] for r in rows if r["asks"] + 1 < ASKS]


async def follow_up(flow, pid: str, run_id: str, remind: list[str]) -> None:
    """After a turn of the lead: remind it of what it left unanswered, and give it what it does not have yet."""
    async with _lock(flow, pid):
        with flow.conn() as c:
            rows = [r for r in c.execute(f"SELECT id, text FROM chat_message WHERE {_OPEN} AND run_id = ?",
                                         (pid, ASKS, run_id)) if r["id"] in remind]
        try:
            await _send_each(flow, pid, run_id, rows, REMINDER)
        except RunError as e:
            if e.code not in BUSY_CODES:
                raise  # ended or busy: a new lead gets them
    _changed(flow, pid)
    await deliver(flow, pid)


def waiting_projects(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT project_id FROM chat_message WHERE who = 'person'"
                                       " AND state != 'answered' AND asks < ?", (ASKS,))]


def answer(conn: sqlite3.Connection, data_dir, pid: str, message_id: str, text: str) -> None:
    """The lead's answer to one message of the person. Raises ValueError with what is wrong. The caller commits."""
    if not text.strip():
        raise ValueError("the answer is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the answer is too long: at most {MAX_TEXT} characters")
    state = numbers(conn, data_dir, pid)
    db.begin_write(conn)
    row = conn.execute("SELECT state FROM chat_message WHERE id = ? AND project_id = ? AND who = 'person'",
                       (message_id, pid)).fetchone()
    if not row:
        raise ValueError(f"no chat message {message_id} of the person in this project")
    if row["state"] == "answered":
        raise ValueError(f"{message_id} is already answered")
    conn.execute("UPDATE chat_message SET state = 'answered' WHERE id = ?", (message_id,))
    add(conn, pid, "lead", text, reply_to=message_id, numbers=state)
