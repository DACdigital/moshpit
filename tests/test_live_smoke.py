"""One live smoke test. Uses the real Claude Code worker on the seat, model haiku, tiny task.

Opt in with MOSHPIT_LIVE=1. Run: MOSHPIT_LIVE=1 uv run pytest tests/test_live_smoke.py -s
"""

import asyncio
import json
import os

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.runs.manager import RunManager
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.workers.base import Decision
from moshpit.workers.claude import ClaudeAdapter

pytestmark = pytest.mark.skipif(os.environ.get("MOSHPIT_LIVE") != "1", reason="set MOSHPIT_LIVE=1 to run")

TASK = (
    "Do exactly this and nothing else. 1) Use the Bash tool once to run: "
    "python3 -c \"open('hello.txt', 'w').write('hi')\"  "
    "2) Call moshpit_done with the summary 'created hello.txt'. Do not read other files."
)


class AllowGate:
    def __init__(self):
        self.calls = []

    async def request_decision(self, gate_point, role, action, context):
        self.calls.append((gate_point, role, action))
        print(f"  gate: {gate_point} {json.dumps(action)[:120]}")
        return Decision(True)

    async def decide(self, *a):
        raise RuntimeError("not used")


def test_live_start_gate_done(tmp_path, repo):
    write_template(repo, "Demo", "demo")
    path = tmp_path / "db" / "live.db"
    db.init_db(path)
    conn = db.connect(path)
    sync_project(conn, repo)
    # The first live run used acceptEdits, which auto-allowed `echo > file`; the adapter now uses default mode.
    # Tiny and cheap: haiku, nothing pre-allowed (so Bash hits the gate), few turns, small cap.
    conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'", (json.dumps({
        "model": "haiku", "tools": {"allow": ["Read"], "deny": []},
        "budget": {"usd_per_task": 0.5, "max_turns": 8}}),))
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, description, status, branch,"
                 " created_by, created_at) VALUES ('demo','T-1','u1','discovery','Say hi',?, 'ready','task/T-1','t',?)",
                 (TASK, db.now()))
    conn.commit()
    gate = AllowGate()
    mgr = RunManager(path, EventBus(), ClaudeAdapter(), gate, tmp_path / "data")

    async def go():
        r = await mgr.start_run("demo", "A-05", "T-1")
        print("started", r["id"], r["state"])
        for _ in range(900):  # up to 3 minutes
            await asyncio.sleep(0.2)
            if mgr.get_run("demo", "A-05.1")["status"] != "running":
                break
        await mgr.stop_all()
        return mgr.get_run("demo", "A-05.1")

    run = asyncio.run(go())
    print("status:", run["status"], "exit:", run["exit_reason"], "session:", run["session_id"])
    print("version:", run["worker_version"], "cost estimate (micro USD):", run["cost_estimate_usd_micro"])
    print("context used:", run["context_used"])
    print("events:", [e["kind"] for e in run["events"]])
    print("meter:", mgr.meter())
    task = conn.execute("SELECT status FROM task WHERE id = 'T-1'").fetchone()[0]
    print("task status:", task)
    wt = conn.execute("SELECT worktree_path FROM task WHERE id = 'T-1'").fetchone()[0]
    print("hello.txt:", (open(os.path.join(wt, "hello.txt")).read().strip()
                         if os.path.exists(os.path.join(wt, "hello.txt")) else None))
    assert run["status"] == "finished" and run["exit_reason"] == "completed"
    assert gate.calls, "the Bash call should have gone through the gate"
    assert task == "review"
