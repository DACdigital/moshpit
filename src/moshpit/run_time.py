"""Split the time of one run into kinds. Pure: records in, (start, end, kind) segments in whole seconds out.
The result holds only times and kinds, never a command, a file name or a text.

Every record becomes an interval with a rank; each second takes the kind of the lowest rank that covers it."""

import heapq
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise

from moshpit.command_kind import command_kind

# BEHIND: a background command that only waits, which counts only while nothing else goes on.
(LIMIT, WAIT, TESTS, COMMANDS, EDITING, WAITING_COMMAND, BACKGROUND, NO_RESULT, SERVER, TURN, BEHIND, PAUSED,
 QUIET, IDLE) = range(14)
_RECORDED = {LIMIT, WAIT, SERVER, PAUSED, IDLE}  # these keep their kind however long nothing is heard
# No event for this long while a turn is on: the run is stopped. An open tool call may be quiet for OPEN_CALL_S.
SILENT_STOP_S = 1800
OPEN_CALL_S = 7200
_TOOL_RANK = {"tests": TESTS, "commands": COMMANDS, "thinking": EDITING, "wait_ci": WAITING_COMMAND}
_EDITING = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
_POLLS = {"BashOutput", "TaskOutput", "KillShell", "TaskStop"}
_ACTIVITY = {"assistant", "tool_call", "tool_result", "permission_request", "question"}
_TURN_STARTS = {"turn_started", "message_delivered", "chat_delivered"}  # system events
_BACKGROUND_ID = re.compile(r"running in background with ID: ([\w-]+)")
_OVER = re.compile(r"<status>(completed|failed|killed|stopped)</status>")


@dataclass(frozen=True)
class Wait:
    """An approval of the run that someone had to decide. blocking: the agent cannot go on (a permission request);
    else it counts only while the agent is asking or has ended its turn."""
    start: str
    end: str | None
    kind: str  # wait_person or wait_agent
    blocking: bool


def seconds(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp())


def _tool_kind(name: str, args: dict, commands: Sequence[list[str]]) -> str:
    if name == "Bash":
        return command_kind(str(args.get("command") or ""), commands)
    return "thinking" if name in _EDITING or name.startswith("mcp__moshpit__") else "commands"


def _turns(start: int, end: int, events: list) -> tuple[list, list]:
    """(open, closed) turn intervals. A turn is open from the start of the run."""
    opened: list[tuple[int, int]] = []
    closed: list[tuple[int, int]] = []
    since, running = start, True
    for t, kind, p in events:
        starts = kind in _ACTIVITY or (kind == "system" and p.get("event") in _TURN_STARTS)
        if (running and kind == "turn_end") or (not running and starts):
            (opened if running else closed).append((since, t))
            since, running = t, not running
    (opened if running else closed).append((since, end))
    return opened, closed


def _tools(end: int, events: list, commands: Sequence[list[str]]) -> tuple[list, list]:
    """(intervals of the tool and background rank, intervals in which the agent is asking a question)."""
    out, asking = [], []
    results = {p["id"]: (t, str(p.get("summary") or "")) for t, k, p in events if k == "tool_result"}
    ends = [t for t, k, _ in events if k == "turn_end"]
    background: dict[str, tuple[int, str]] = {}  # id -> (start, kind)
    for t, kind, p in events:
        if kind != "tool_call":
            continue
        name, args = str(p.get("name") or ""), p.get("input") or {}
        done, summary = results.get(p.get("id"), (None, ""))
        stop = done if done is not None else next((e for e in ends if e >= t), end)
        if name.startswith("mcp__moshpit__moshpit_ask"):
            asking.append((t, stop))
        polled = str(args.get("task_id") or args.get("bash_id") or args.get("shell_id") or "")
        if name in _POLLS and polled in background:  # the time is the background command's
            since, what = background[polled]
            if what == "wait_ci" and done is not None:  # the agent is blocked on it
                out.append((t, done, WAITING_COMMAND, what))
            if done is not None and (_OVER.search(summary) or name in ("KillShell", "TaskStop")):
                del background[polled]
                out.append((since, done, BEHIND if what == "wait_ci" else BACKGROUND, what))
            continue
        tool = _tool_kind(name, args, commands)
        if done is None:
            out.append((t, stop, NO_RESULT, "unknown"))
        elif args.get("run_in_background") and (found := _BACKGROUND_ID.search(summary)):
            background[found.group(1)] = (t, tool)
        else:
            out.append((t, done, _TOOL_RANK[tool], tool))
    out += [(since, next((e for e in ends if e >= since), end), BACKGROUND, "unknown") for since, _ in background.values()]
    return out, asking


def _paused_by_limit(end: int, events: list) -> list:
    out, since = [], None
    for t, kind, p in events:
        if kind == "rate_limit" and p.get("status") == "paused" and since is None:
            since = t
        elif kind == "rate_limit" and p.get("status") == "resumed" and since is not None:
            out.append((since, t, LIMIT, "wait_limit"))
            since = None
    return out + ([(since, end, LIMIT, "wait_limit")] if since is not None else [])


def _flatten(start: int, end: int, intervals: list) -> list[tuple[int, int, str]]:
    intervals = sorted((max(a, start), min(b, end), rank, kind) for a, b, rank, kind in intervals if a < end and b > start)
    points = sorted({start, end, *(i[0] for i in intervals), *(i[1] for i in intervals)})
    active: list[tuple[int, int, str]] = []  # (rank, end, kind)
    out: list[tuple[int, int, str]] = []
    n = 0
    for a, b in zip(points, points[1:], strict=False):
        while n < len(intervals) and intervals[n][0] <= a:
            heapq.heappush(active, (intervals[n][2], intervals[n][1], intervals[n][3]))
            n += 1
        while active[0][1] <= a:
            heapq.heappop(active)
        kind = active[0][2]
        if out and out[-1][2] == kind:
            out[-1] = (out[-1][0], b, kind)
        else:
            out.append((a, b, kind))
    return out


def split(started_at: str, ended_at: str, events: Iterable[tuple[str, str, dict]], waits: Sequence[Wait] = (),
          pauses: Sequence[tuple[str, str | None]] = (), *, project_commands: Sequence[list[str]] = (),
          cut_by_restart: bool = False, gaps: Sequence[tuple[str, str]] = ()) -> list[tuple[int, int, str]]:
    """events: (ts, kind, payload) of the run in order. pauses: when the crew was paused (end None: still is).
    cut_by_restart: the run was ended by the next server start, so after its last event moshpit was not running.
    gaps: when the server did not run (the computer slept). That time is in no segment. Elsewhere, a turn or an open
    call with no event for longer than the server lets pass is "unknown": nothing tells work from sleep there."""
    start, end = seconds(started_at), seconds(ended_at)
    # A call recovered from the transcript carries the time of the recovery, not of the call.
    rows = [(seconds(ts), k, p) for ts, k, p in events if p.get("source") != "transcript"]
    opened, closed = _turns(start, end, rows)
    tools, asking = _tools(end, rows, project_commands)
    intervals = [(start, end, IDLE, "idle"), *tools, *_paused_by_limit(end, rows)]
    intervals += [(a, b, TURN, "thinking") for a, b in opened]
    intervals += [(seconds(a), seconds(b) if b else end, PAUSED, "crew_paused") for a, b in pauses]
    # A pause only replaces idle time: it ranks above IDLE, and every working interval ranks above it.
    for w in waits:
        a, b = seconds(w.start), seconds(w.end) if w.end else end
        held = [(a, b)] if w.blocking else [(max(a, x), min(b, y)) for x, y in closed + asking]
        intervals += [(x, y, WAIT, w.kind) for x, y in held]
    if cut_by_restart:
        intervals.append((rows[-1][0] if rows else start, end, SERVER, "server_stopped"))
    if end <= start:
        return []
    slept = [(seconds(a), seconds(b)) for a, b in gaps]
    times = sorted({start, end, *(t for t, _, _ in rows if start < t < end)})
    for a, b in _quiet(times, tools, slept):
        over = [(max(x, a), min(y, b), rank, kind) for x, y, rank, kind in intervals
                if rank not in _RECORDED and x < b and y > a]
        intervals = [(x2, y2, rank, kind) for x, y, rank, kind in intervals
                     for x2, y2 in (((x, y),) if rank in _RECORDED else _without(x, y, a, b))]
        intervals += [(x, y, QUIET, "unknown") for x, y, _, _ in over]
    segments = _flatten(start, end, intervals)
    for a, b in slept:
        segments = [(x2, y2, kind) for x, y, kind in segments for x2, y2 in _without(x, y, a, b)]
    return segments


def _without(x: int, y: int, a: int, b: int) -> list[tuple[int, int]]:
    """What is left of x..y outside a..b."""
    return [(p, q) for p, q in ((x, min(y, a)), (max(x, b), y)) if q > p]


def _quiet(times: list[int], tools: list, slept: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Stretches between two events that are longer, not counting recorded sleep, than the server lets pass."""
    out = []
    for a, b in pairwise(times):
        awake = b - a - sum(max(0, min(b, y) - max(a, x)) for x, y in slept)
        if awake > (OPEN_CALL_S if any(x < b and y > a for x, y, _, _ in tools) else SILENT_STOP_S):
            out.append((a, b))
    return out
