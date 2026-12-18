"""Token use of Claude Code sessions, from the session transcripts (jsonl). Prints numbers only, never message text.

Run: uv run python tools/lead_usage.py <project dir> [--session ID ...] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--json]
<project dir> is a path, or a directory name under ~/.claude/projects/. A name that starts with a dash must come
after --, with the options before it: uv run python tools/lead_usage.py --json -- -home-me-projects-app
Per session and per model: calls, input, cache-read, cache-write and output tokens, cost in USD at assumed list prices,
share of the total cost, and the context per call (median, min, max). Calls with no usage count as calls only.
Prefix = context of the first call with usage.
One call = one assistant message id; the transcript repeats the same id once per content block, so repeats are dropped.
Sub-agent (sidechain) calls are skipped unless --sidechains is given. Reads files only; writes nothing.
"""

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# USD per million tokens. These rates are assumptions to verify against current API pricing; they were
# set on 2026-12-18 and this tool does not check them. Cache read = 0.1 x input,
# cache write = 1.25 x input (5 minute ttl) or 2 x input (1 hour ttl). Unknown models are counted but not priced.
PRICES: dict[str, dict[str, float]] = {
    "opus": {"input": 5.0, "output": 25.0},
    "sonnet": {"input": 3.0, "output": 15.0},
    "haiku": {"input": 1.0, "output": 5.0},
}
CACHE_READ_X, CACHE_WRITE_5M_X, CACHE_WRITE_1H_X = 0.1, 1.25, 2.0


def family(model: str) -> str | None:
    return next((f for f in PRICES if f in model.lower()), None)


@dataclass
class Call:
    ts: str
    model: str
    input: int
    read: int
    write: int
    write_1h: int
    output: int

    @property
    def context(self) -> int:
        return self.input + self.read + self.write

    @property
    def cost(self) -> float | None:
        p = PRICES.get(family(self.model) or "")
        if not p:
            return None
        w5 = self.write - self.write_1h
        per_m = (self.input + self.read * CACHE_READ_X + w5 * CACHE_WRITE_5M_X + self.write_1h * CACHE_WRITE_1H_X)
        return (per_m * p["input"] + self.output * p["output"]) / 1e6


@dataclass
class Group:
    calls: list[Call] = field(default_factory=list)

    def raw_cost(self) -> float | None:
        costs = [c.cost for c in self.calls]
        return None if any(x is None for x in costs) else sum(x for x in costs if x is not None)

    def stats(self) -> dict[str, Any]:
        # Calls with no usage count as calls, but not in the context stats.
        ctx = [c.context for c in self.calls if c.context > 0]
        cost = self.raw_cost()
        return {
            "calls": len(self.calls),
            "input": sum(c.input for c in self.calls),
            "cache_read": sum(c.read for c in self.calls),
            "cache_write": sum(c.write for c in self.calls),
            "output": sum(c.output for c in self.calls),
            "cost_usd": None if cost is None else round(cost, 2),
            "context_median": int(statistics.median(ctx)) if ctx else 0,
            "context_min": min(ctx, default=0),
            "context_max": max(ctx, default=0),
            "prefix": ctx[0] if ctx else 0,
        }


def parse_session(path: Path, sidechains: bool = False) -> list[Call]:
    """Calls of one transcript in time order; one per assistant message id (the last repeat wins)."""
    by_id: dict[str, Call] = {}
    for line in path.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant" or (d.get("isSidechain") and not sidechains):
            continue
        m = d.get("message") or {}
        u = m.get("usage")
        if not isinstance(u, dict) or not m.get("id") or m.get("model") in (None, "<synthetic>"):
            continue
        cc = u.get("cache_creation") or {}
        write = u.get("cache_creation_input_tokens") or 0
        by_id[m["id"]] = Call(
            ts=str(d.get("timestamp") or ""), model=m["model"], input=u.get("input_tokens") or 0,
            read=u.get("cache_read_input_tokens") or 0, write=write,
            write_1h=min(write, cc.get("ephemeral_1h_input_tokens") or 0), output=u.get("output_tokens") or 0)
    return sorted(by_id.values(), key=lambda c: c.ts)


def project_path(arg: str) -> Path:
    p = Path(arg).expanduser()
    return p if p.is_dir() else Path.home() / ".claude" / "projects" / arg


def in_range(c: Call, since: str | None, until: str | None) -> bool:
    day = c.ts[:10]
    return (not since or day >= since) and (not until or day <= until)


def collect(project: Path, sessions: list[str], since: str | None, until: str | None,
            sidechains: bool = False) -> dict[str, dict[str, Group]]:
    """{session id: {model: Group}}, sessions in file order by name."""
    out: dict[str, dict[str, Group]] = {}
    for f in sorted(project.glob("*.jsonl")):
        if sessions and not any(f.stem.startswith(s) for s in sessions):
            continue
        for c in parse_session(f, sidechains):
            if in_range(c, since, until):
                out.setdefault(f.stem, defaultdict(Group))[c.model].calls.append(c)
    return out


def summarize(data: dict[str, dict[str, Group]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # Shares use unrounded costs, so a small total does not round to 0.00 and turn every share into n/a.
    total_cost = sum(g.raw_cost() or 0.0 for models in data.values() for g in models.values())
    for sid, models in data.items():
        for model, g in sorted(models.items()):
            s = g.stats()
            raw = g.raw_cost()
            share = round(100 * raw / total_cost, 1) if raw is not None and total_cost else None
            rows.append({"session": sid, "model": model, **s, "cost_share_pct": share})
    return rows


def table(rows: list[dict[str, Any]]) -> str:
    head = ["session", "model", "calls", "input", "cache_read", "cache_write", "output", "cost_usd", "share%",
            "ctx_med", "ctx_min", "ctx_max", "prefix"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        cost = "n/a" if r["cost_usd"] is None else f"{r['cost_usd']:.2f}"
        share = "n/a" if r["cost_share_pct"] is None else f"{r['cost_share_pct']:.1f}"
        lines.append("| " + " | ".join([
            r["session"][:8], r["model"], str(r["calls"]), f"{r['input']:,}", f"{r['cache_read']:,}",
            f"{r['cache_write']:,}", f"{r['output']:,}", cost, share, f"{r['context_median']:,}",
            f"{r['context_min']:,}", f"{r['context_max']:,}", f"{r['prefix']:,}"]) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Token use per session and model, from Claude Code transcripts.")
    ap.add_argument("project", help="directory name under ~/.claude/projects/, or a path")
    ap.add_argument("--session", action="append", default=[], help="session id or id prefix (repeatable)")
    ap.add_argument("--since", help="first day, YYYY-MM-DD (UTC, from call timestamps)")
    ap.add_argument("--until", help="last day, YYYY-MM-DD")
    ap.add_argument("--sidechains", action="store_true", help="include sub-agent calls")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    a = ap.parse_args(argv)
    for d in (a.since, a.until):
        if d:
            date.fromisoformat(d)
    proj = project_path(a.project)
    if not proj.is_dir():
        print(f"no such project dir: {proj.name}", file=sys.stderr)
        return 2
    rows = summarize(collect(proj, a.session, a.since, a.until, a.sidechains))
    print(json.dumps(rows, indent=1) if a.json else table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
