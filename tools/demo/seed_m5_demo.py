"""Seed a running moshpit with M5 demo data: questions, a proposal, a decision, advisor triggers. Invented content.

Run: uv run python tools/demo/seed_m5_demo.py <base url> <repo dir> <db file>
No model calls: it uses the HTTP API, raises the gates in the database file (the API has no route for that)
and inserts the advisor triggers.
"""

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from moshpit import db as database
from moshpit.gates import approvals


def call(base: str, method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read() or "null")


def main(base: str, repo: str, db: str) -> None:
    Path(repo).mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", repo], check=True)
    call(base, "POST", "/v1/projects", {"name": "Rowing log", "repo_path": repo, "id": "rowing", "create_repo": True})
    pp = "/v1/projects/rowing"
    c = database.connect(db)

    def q(title: str, **p):
        return approvals.raise_gate(c, None, "rowing", "question", title, payload=p).approval

    q("PO: Can a member cancel a booking after the slot starts?", question="Can a member cancel a booking after the slot starts?",
      context="The cancel flow of the invented rowing log. Late cancels leave a boat idle.", options=["Yes, at once", "No", "Only the captain"],
      recommendation="Only the captain", blocking=True)
    q("PO: Which colour is the booking button?", question="Which colour is the booking button?",
      context="Small choice, work goes on either way.", options=["Green", "Blue"], recommendation="Green", blocking=False)
    done = q("PO: Do we show boat names or numbers?", question="Do we show boat names or numbers?", context="Display only.",
             options=["Names", "Numbers"], recommendation="Names", blocking=False)
    call(base, "POST", f"{pp}/approvals/{done['id']}/decide", {"outcome": "answer", "answer": "Names", "note": ""})
    approvals.raise_gate(c, None, "rowing", "proposal", "Cut: payments from phase 1", payload={
        "kind": "cut", "title": "Drop payments from phase 1", "why": "Nobody asked for payments in Discovery and it doubles the setlist.",
        "effect_goal": "Phase 1 reaches the double-booking goal sooner.", "effect_cost": "About 18 hours less work.",
        "effect_risk": "Members may ask for payments later.", "changes": ["Remove epic E-4 Payments", "Move FR-09 to the backlog"]})
    c.executemany("INSERT OR IGNORE INTO advisor_trigger (project_id, key, kind, reason, run_id, fired_at) VALUES ('rowing',?,?,?,NULL,?)", [
        ("t1", "phase", "Discovery was signed off", "2026-12-08T09:00:00+00:00"),
        ("t2", "cost", "Spend passed half of the budget", "2026-12-08T09:30:00+00:00"),
        ("t3", "failures", "Two tasks are stuck", "2026-12-08T09:45:00+00:00")])
    c.commit()
    c.commit()
    print(json.dumps(call(base, "GET", pp + "/inbox"))[:300])


if __name__ == "__main__":
    main(*sys.argv[1:4])
