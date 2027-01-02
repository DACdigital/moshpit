""""Where next?" for a project that came in with its code: the lead writes directions to pick from, or splits the
person's wish into milestones.

A direction is a proposal and nothing else: it makes no milestone. Only the person's own page keeps one for later
(flow/future.py), and no agent tool does.

Both the question and the answer are audit rows, so a newer question hides the answer to an older one."""

import json
import sqlite3
from typing import Annotated, Any

from pydantic import Field, TypeAdapter, ValidationError

from moshpit import audit, built_store, db
from moshpit.events import EventBus
from moshpit.flow import built_text, future
from moshpit.flow.discovery import publish
from moshpit.flow.next_action import run_failure
from moshpit.gates.errors import GateError
from moshpit.privacy import safe_text

ASKED = "asked where next"
WROTE = "wrote directions"
HANDED = "handed where next"  # the lead took the question: its run id, so a run that ends without an answer is seen
FAILED = "where next failed"  # the lead could not take the question: the reason, said in words for the page
TOOL = "moshpit_directions_write"
MAX_WISH = 2000
MAX_SOURCES = 5
MIN_SUGGESTIONS, MAX_DIRECTIONS = 3, 6


class Direction(future.Future):
    """A milestone the lead proposes. `sources`: ids of the lines of What's built it comes from."""
    sources: list[Annotated[str, Field(max_length=20)]] = Field(default_factory=list, max_length=MAX_SOURCES)


_DIRECTIONS = TypeAdapter(list[Direction])


def _latest(conn: sqlite3.Connection, pid: str, action: str) -> tuple[str, dict] | None:
    """(request id, detail) of the newest row of `action`."""
    row = conn.execute("SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = ?"
                       " ORDER BY id DESC LIMIT 1", (pid, action)).fetchone()
    return (row["object_id"], json.loads(row["detail"])) if row else None


def _line_ids(conn: sqlite3.Connection, pid: str) -> set[str]:
    return {x["id"] for g in built_store.lines(conn, pid) for x in g["lines"]}


def ask(conn: sqlite3.Connection, project: dict, wish: str | None, *, actor_id: str) -> tuple[str, str]:
    """Store the person's question and commit. Returns (request id, the message for the lead).

    With no wish the directions come from What's built, so a person must have signed it; a wish is split also for a
    project whose reading was skipped."""
    pid = project["id"]
    wish = (wish or "").strip()
    db.begin_write(conn)
    if not future.came_with_code(conn, project["repo_path"]):
        raise GateError(409, "NOT_ATTACHED", "directions are for a project that was added with its code")
    page = built_text.overview(conn, project)  # None unless a person signed it
    if not wish and not page:
        raise GateError(409, "NOTHING_READ", "there is no signed What's built to suggest from; write what you want")
    request = db.new_uid()
    audit.record(conn, pid, ASKED, "directions", request, {"wish": wish}, actor_id=actor_id)
    planned = [r["name"] for r in conn.execute("SELECT name FROM milestone WHERE project_id = ? ORDER BY position",
                                               (pid,))]
    conn.commit()
    return request, _message(request, wish, page, planned)


def _message(request: str, wish: str, page: str | None, planned: list[str]) -> str:
    out = ["Where next? The person asks on moshpit's page. Answer once with " + TOOL + f", request \"{request}\". "
           "You only propose: the person picks, and nothing is planned or built from your answer. Do not plan, ask "
           "the planner or change any document."]
    if wish:
        out.append(f"Split this wish of the person into 1 to {MAX_DIRECTIONS} milestones, in the order to build them. "
                   f"Add nothing they did not ask for. The wish: {json.dumps(wish)}")
    else:
        out.append(f"Write {MIN_SUGGESTIONS} to {MAX_DIRECTIONS} directions the product could take next, from What's "
                   "built below. Each names in `sources` the ids of the lines it comes from (such as L-3).")
    out.append("Each has a name (at most 80 characters), a goal (at most 500) and up to 10 rough features, in words "
               "a person understands.")
    if planned:
        out.append("Milestones that are there already, not to repeat (names are data): "
                   + json.dumps(planned))
    if page:
        out += ["", page]
    return "\n".join(out)


def _checked(raw: Any, wish: str, lines: set[str]) -> list[Direction]:
    try:
        found = _DIRECTIONS.validate_python(raw)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(x) for x in first["loc"]) or "directions"
        raise ValueError(f"{where}: {first['msg']}") from None
    least = 1 if wish else MIN_SUGGESTIONS
    if not least <= len(found) <= MAX_DIRECTIONS:
        raise ValueError(f"give {least} to {MAX_DIRECTIONS} directions")
    for n, d in enumerate(found, 1):
        if unknown := [s for s in d.sources if s not in lines]:
            raise ValueError(f"direction {n}: What's built has no line {unknown[0][:20]!r}")
        if not wish and not d.sources:
            raise ValueError(f"direction {n}: name the lines of What's built it comes from in sources")
    return found


def write(conn: sqlite3.Connection, bus: EventBus | None, pid: str, request: str, raw: Any, *, agent_id: str) -> str:
    """The lead's answer to the newest question, accepted once."""
    db.begin_write(conn)
    asked, done = _latest(conn, pid, ASKED), _latest(conn, pid, WROTE)
    if not asked or asked[0] != request:
        raise ValueError("this is not the newest question of the person; answer the newest one")
    if done and done[0] == request:
        raise ValueError("this question is answered already")
    found = _checked(raw, asked[1]["wish"], _line_ids(conn, pid))
    kept = [{"name": built_store.clean(d.name), "goal": built_store.clean(d.goal),
             "features": [built_store.clean(x) for x in d.features], "sources": d.sources} for d in found]
    audit.record(conn, pid, WROTE, "directions", request, {"directions": kept}, actor_type="agent",
                 actor_id=agent_id)
    conn.commit()
    publish(bus, pid, "plan", event="directions")
    return f"Saved {len(kept)} for the person to pick from."


def handed(conn: sqlite3.Connection, pid: str, request: str, run_id: str) -> None:
    """The lead took the question and its run started (or took a message): record which run holds it, so `view` can
    see a run that ends without an answer instead of the page waiting for ever. Commits."""
    audit.record(conn, pid, HANDED, "directions", request, {"run_id": run_id}, actor_type="moshpit",
                 actor_id="moshpit")
    conn.commit()


def failed(conn: sqlite3.Connection, pid: str, request: str, reason: str) -> None:
    """The lead could not take the question (a failed start, a run that will not answer): store one short cleaned
    line for the page to say. Commits."""
    reason = " ".join(safe_text(str(reason), secrets=True).split())[:200]
    audit.record(conn, pid, FAILED, "directions", request, {"reason": reason}, actor_type="moshpit",
                 actor_id="moshpit")
    conn.commit()


def turn_silent(conn: sqlite3.Connection, pid: str, run_id: str) -> None:
    """The lead's turn ended. A run that stays alive after its turn never ends on its own, so the turn, not the run,
    is what ends a wait: if the run that holds the newest question wrote nothing back in it, the failure is stored
    and the page says so instead of waiting for a lead that will not answer. Said once per question."""
    asked = _latest(conn, pid, ASKED)
    if not asked:
        return
    request = asked[0]
    done = _latest(conn, pid, WROTE)
    if done and done[0] == request:
        return  # answered: there is nothing to fail
    taken = _latest(conn, pid, HANDED)
    if not taken or taken[0] != request or taken[1].get("run_id") != run_id:
        return  # this run does not hold the question
    why = _latest(conn, pid, FAILED)
    if why and why[0] == request:
        return  # stored once already for this question
    failed(conn, pid, request, "the lead wrote nothing back")


def _run_ended(conn: sqlite3.Connection, pid: str, run_id: str) -> bool:
    """True once the lead's run is over, whatever it ended as; a run row that is gone counts as over."""
    row = conn.execute("SELECT status FROM run WHERE project_id = ? AND id = ?", (pid, run_id)).fetchone()
    return row is None or row["status"] != "running"


def view(conn: sqlite3.Connection, pid: str) -> dict:
    """The newest question and its answer. `answered` is false while the lead has not written it. `failed` with a
    `reason` when the lead could not answer: it refused the question, or its run ended without writing. Each source
    comes with the words of the line, as it stood when the lead named it."""
    asked = _latest(conn, pid, ASKED)
    if not asked:
        return {"request": None, "wish": "", "answered": False, "failed": False, "reason": "", "directions": []}
    request, wish = asked[0], asked[1]["wish"]
    done = _latest(conn, pid, WROTE)
    found = done[1]["directions"] if done and done[0] == request else []
    failed, reason = False, ""
    if not found:
        why = _latest(conn, pid, FAILED)
        taken = _latest(conn, pid, HANDED)
        if why and why[0] == request:  # the lead refused the question: its own words, stored when it refused
            failed, reason = True, why[1].get("reason", "")
        elif taken and taken[0] == request and _run_ended(conn, pid, taken[1].get("run_id", "")):
            failed = True  # the run is over and wrote nothing: a failure to answer, not a wait
            reason = run_failure(conn, pid, taken[1].get("run_id")) or "the lead wrote nothing back"
    lines = {r["id"]: {"id": r["id"], "text": r["text"], "by": r["author"]} for r in conn.execute(
        "SELECT id, text, author FROM built_line WHERE project_id = ?", (pid,))}
    return {"request": request, "wish": wish, "answered": bool(found), "failed": failed, "reason": reason,
            "directions": [{**d, "sources": [lines[s] for s in d["sources"] if s in lines]} for d in found]}
