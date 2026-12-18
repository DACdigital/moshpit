"""Context use per run, from a moshpit database: tokens per turn and peak, handoffs, file reads and re-reads.

Run: uv run python tools/context_report.py <moshpit.db> <project id> [run id prefix ...]
Prints one markdown table per role group (Discovery, Design, Build, other) and the re-read files.
Peak and window are absolute token counts (the window is the one the peak was read against), read from the run row (schema 20 and later). A run stored before that
falls back to the turn_end events (window = max_tokens), and prints "window unknown" when it has neither.
Peak % is the stored share.
Reads the database read-only.
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict

PHASE = {"analyst": "Discovery", "architect": "Discovery", "fetcher": "Discovery", "designer": "Design",
         "planner": "Build", "backend-dev": "Build", "frontend-dev": "Build", "qa": "Build", "reviewer": "Build",
         "devops": "Build", "docs-writer": "Build", "agentic-engineer": "Build"}


def report(db: str, pid: str, prefixes: list[str]) -> str:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    roles = {r["id"]: r["role_id"] for r in c.execute("SELECT id, role_id FROM agent WHERE project_id = ?", (pid,))}
    groups: dict[str, list[str]] = defaultdict(list)
    rereads: list[str] = []
    for run in c.execute("SELECT * FROM run WHERE project_id = ? ORDER BY created_at", (pid,)):
        if prefixes and not any(run["id"].startswith(p) for p in prefixes):
            continue
        ctx, reads, tools, handoffs, chars, window = [], Counter(), Counter(), 0, 0, 0
        for e in c.execute("SELECT kind, payload FROM run_event WHERE project_id = ? AND run_id = ? ORDER BY seq",
                           (pid, run["id"])):
            p = json.loads(e["payload"] or "{}")
            if e["kind"] == "turn_end" and p.get("context"):
                ctx.append(p["context"]["total_tokens"])
                # Window is the max max_tokens over turns while Peak % is the stored max per-turn fraction; the two disagree when max_tokens changes mid-run.
                window = max(window, p["context"].get("max_tokens") or 0)
            elif e["kind"] == "tool_call":
                tools[p.get("name")] += 1
                if p.get("name") in ("Read", "NotebookRead"):
                    reads[str((p.get("input") or {}).get("file_path"))] += 1
            elif e["kind"] == "tool_result":
                chars += len(str(p.get("summary") or ""))
            elif e["kind"] == "system" and p.get("event") == "handoff_requested":
                handoffs += 1
        role = roles.get(run["agent_id"], "?")
        again = {f: n for f, n in reads.items() if n > 1}
        rereads += [f"{run['id']}: {f} x{n}" for f, n in sorted(again.items())]
        stored = run.keys()  # a database older than schema 20 has no token columns
        peak_tokens = (run["context_peak_tokens"] if "context_peak_tokens" in stored else None) or max(ctx, default=0)
        window = (run["context_peak_window"] if "context_peak_window" in stored else None) or window  # the window of the peak; the stored value wins
        window_text = f"{window:,}" if window else "window unknown"  # never guess a window
        top = ", ".join(f"{k} {v}" for k, v in tools.most_common(4))
        groups[PHASE.get(role, "Other")].append(
            f"| {run['id']} | {role} | {len(ctx)} | {' '.join(f'{t // 1000}k' for t in ctx[-8:])} | "
            f"{peak_tokens:,} | {window_text} | {round((run['context_peak'] or 0) * 100)}% | {handoffs}{' (from ' + run['handoff_from'] + ')' if run['handoff_from'] else ''} | "
            f"{sum(reads.values())} / {len(reads)} | {sum(again.values()) - len(again)} | {chars // 1000}k | {top} | "
            f"{run['exit_reason'] or run['status']} |")
    out = []
    for g in ("Discovery", "Design", "Build", "Other"):
        if groups.get(g):
            out += [f"### {g}", "",
                    "| Run | Role | Turns | Context per turn (last 8) | Peak tokens | Window tokens | Peak % | Handoffs "
                    "| Reads / files | Re-reads | Tool result text | Top tools | End |",
                    "|---|---|---|---|---|---|---|---|---|---|---|---|---|", *groups[g], ""]
    if rereads:
        out += ["Re-read files:", "", *[f"- {r}" for r in rereads], ""]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Context use per run, from a moshpit database (read-only).")
    ap.add_argument("db", help="path to moshpit.db")
    ap.add_argument("project", help="project id")
    ap.add_argument("run_prefix", nargs="*", help="only runs whose id starts with one of these")
    a = ap.parse_args(argv)
    print(report(a.db, a.project, a.run_prefix))
    return 0


if __name__ == "__main__":
    sys.exit(main())
