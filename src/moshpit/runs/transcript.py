"""Read a Claude Code session transcript to fill gaps in a run's event log.

A run that is interrupted, or whose event pump drops events, loses usage and tool calls in run_event.
The session transcript on disk still has them. When a run ends, moshpit compares the two and records
what is missing, marked with source "transcript".
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class TranscriptSummary:
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    tool_calls: list[dict] = field(default_factory=list)  # {"id", "name"} in order
    calls: int = 0  # unique main-thread message ids
    context_sum: int = 0  # per call: input + cache read + cache write
    context_max: int = 0


def projects_root(config_dir: str | None = None) -> Path:
    base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def find(root: Path, session_id: str | None) -> Path | None:
    if not session_id or not root.is_dir():
        return None
    for p in root.glob(f"*/{session_id}.jsonl"):
        return p
    return None


def summarize(path: Path) -> TranscriptSummary:
    """Usage summed over unique API messages (Claude Code writes one line per content block, each with
    the same message id and usage), and the main-thread tool calls. Sidechain lines are left out."""
    usage: dict[str, dict] = {}
    s = TranscriptSummary()
    seen: set[Any] = set()
    with open(path, errors="replace") as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o, dict) or o.get("type") != "assistant" or o.get("isSidechain"):
                continue
            msg = o.get("message") or {}
            mid = msg.get("id") or o.get("uuid")
            if isinstance(msg.get("usage"), dict) and mid:
                usage[mid] = msg["usage"]
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in seen:
                    seen.add(b.get("id"))
                    s.tool_calls.append({"id": b.get("id"), "name": b.get("name")})
    for u in usage.values():
        s.tokens_in += u.get("input_tokens") or 0
        s.tokens_out += u.get("output_tokens") or 0
        s.cache_read += u.get("cache_read_input_tokens") or 0
        s.cache_write += u.get("cache_creation_input_tokens") or 0
        ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        s.calls += 1
        s.context_sum += ctx
        s.context_max = max(s.context_max, ctx)
    return s
