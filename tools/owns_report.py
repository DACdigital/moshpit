"""How often the builders of a run changed files outside their task's `owns`. Reads a moshpit database only.

Run: uv run python tools/owns_report.py --db <database>
--db is required: there is no default, so a real database is never read by accident. Opened read-only.
Per project, over the build tasks that have `owns` (acceptance test tasks and cancelled tasks are left out):
- scope exceptions: tasks whose merge gate listed files outside `owns`, per task with a merge gate;
- those files by kind;
- the cost of a wide `owns`: entries per task, and pairs of tasks that overlap (such tasks cannot run together);
- review rounds that asked for changes, and those with a blocking or should-fix finding on a file outside `owns`.
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from itertools import combinations
from pathlib import Path, PurePosixPath
from typing import Any

from moshpit.flow import plan

MANIFESTS = {"pyproject.toml", "uv.lock", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
             "setup.py", "setup.cfg", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Makefile"}
INITS = {"__init__.py", "__main__.py", "index.js", "index.ts"}


def kind(path: str) -> str:
    p = PurePosixPath(path)
    name = p.name
    if {"tests", "test", "__tests__"} & set(p.parts[:-1]) or name.startswith("test_") or name == "conftest.py" \
            or any(x in name for x in ("_test.", ".test.", ".spec.")):
        return "test"
    if name in INITS:
        return "package init"
    if name in MANIFESTS or (name.startswith("requirements") and name.endswith(".txt")):
        return "manifest"
    if "docs" in p.parts[:-1] or p.suffix in (".md", ".rst"):
        return "docs"
    return "other"


def _project(c: sqlite3.Connection, pid: str) -> dict[str, Any]:
    owns = {r["id"]: json.loads(r["owns"]) for r in c.execute(
        "SELECT id, owns FROM task WHERE project_id = ? AND phase_id = 'build' AND owns IS NOT NULL"
        " AND status != 'cancelled' AND COALESCE(role_id, '') != 'test-agent'", (pid,))}
    gated: set[str] = set()
    outside: dict[str, set[str]] = {}
    for r in c.execute("SELECT task_id, payload FROM approval WHERE project_id = ? AND gate = 'merge'", (pid,)):
        if r["task_id"] not in owns:
            continue
        gated.add(r["task_id"])
        if files := json.loads(r["payload"]).get("outside_owns"):
            outside.setdefault(r["task_id"], set()).update(files)
    rounds = rounds_outside = 0
    for r in c.execute("SELECT task_id, findings FROM review WHERE project_id = ? AND verdict = 'changes'", (pid,)):
        if r["task_id"] not in owns:
            continue
        rounds += 1
        rounds_outside += any(
            f.get("severity") in ("blocking", "should-fix") and f.get("file")
            and not plan.overlaps([f["file"]], owns[r["task_id"]]) for f in json.loads(r["findings"]))
    return {"tasks": len(owns), "gated": len(gated), "excepted": len(outside),
            "outside_files": dict(Counter(kind(f) for files in outside.values() for f in files)),
            "owns_per_task": round(sum(map(len, owns.values())) / len(owns), 2) if owns else 0,
            "pairs": len(owns) * (len(owns) - 1) // 2,
            "overlapping_pairs": sum(bool(plan.overlaps(a, b)) for a, b in combinations(owns.values(), 2)),
            "changes_rounds": rounds, "changes_rounds_outside": rounds_outside}


def report(path: Path) -> dict[str, dict[str, Any]]:
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        return {r["id"]: _project(c, r["id"]) for r in c.execute("SELECT id FROM project ORDER BY id").fetchall()}
    finally:
        c.close()


def render(pid: str, r: dict[str, Any]) -> str:
    rate = f"{r['excepted'] / r['gated']:.2f}" if r["gated"] else "n/a"
    files = ", ".join(f"{k} {n}" for k, n in sorted(r["outside_files"].items())) or "none"
    return (f"project {pid}: {r['tasks']} tasks with owns\n"
            f"  scope exceptions: {r['excepted']} of {r['gated']} tasks with a merge gate ({rate} per task)\n"
            f"  files outside owns: {files}\n"
            f"  owns entries per task: {r['owns_per_task']}; overlapping task pairs: "
            f"{r['overlapping_pairs']} of {r['pairs']}\n"
            f"  review rounds with changes: {r['changes_rounds']}, naming a file outside owns: "
            f"{r['changes_rounds_outside']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", type=Path, required=True)
    args = ap.parse_args(argv)
    if not args.db.is_file():
        print(f"no database at {args.db}", file=sys.stderr)
        return 2
    for pid, r in report(args.db).items():
        print(render(pid, r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
