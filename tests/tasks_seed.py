"""An invented roadmap in the demo database for the Tasks level of the timeline: two milestones, the first one done."""

import json
from pathlib import Path

from moshpit import db
from tests.ui_demo import DEMO_ID

# (name, steps, tasks, after). A task is (name, state, step, column): w works now, u built and not checked,
# b being built, q waiting, x blocked. The column only orders the invented start and end times of done work.
DONE = [
    ("Tickets by e-mail", ["Read mail", "Make a ticket"], [("Mail reader", "w", 1, 0), ("Ticket from a mail", "w", 2, 1)], []),
    ("Customers", ["Know the sender"], [("Customer store", "w", 1, 0), ("Match the sender", "w", 1, 2)], []),
    ("Sign in", ["Sign in"], [("Accounts and sign-in", "w", 1, 1)], []),
    ("Spam filter", ["Hold back spam"], [("Spam rules", "w", 1, 2)], []),
]
OPEN = [
    ("List of open tickets", ["See the list", "Sort it"],
     [("List page", "w", 1, 3), ("Sort by age", "w", 2, 4), ("Sort by customer", "b", 2, 5)], []),
    ("Answer a ticket", ["Write an answer", "Attach a file", "Send it"],
     [("Answer editor", "w", 1, 3), ("Save a draft", "b", 1, 5), ("File upload", "b", 2, 5), ("Send by mail", "q", 3, 6)], []),
    ("Ticket history", ["See what happened"], [("Event log", "w", 1, 3), ("History shown", "u", 1, 4)], []),
    ("Assign a ticket", ["Take it", "Hand it on"], [("Take button", "u", 1, 4), ("Hand to a colleague", "q", 2, 6)], []),
    ("Ticket states", ["Open and close", "Reopen on reply"],
     [("Open and close", "w", 1, 3), ("Reopen on a new mail", "x", 2, 5)], []),
    ("Signature", ["Add my signature"], [("Signature setting", "q", 1, 7)], ["Answer a ticket"]),
    ("Daily summary", ["See the day", "Get it by mail"],
     [("Summary page", "q", 1, 8), ("Morning mail", "q", 2, 9)], ["Answer a ticket"]),
]


# A task that owns the files of an earlier one of its row waits for it.
SHARES = {"Save a draft": ["Answer editor"], "Send by mail": ["Save a draft", "File upload"]}


def stress() -> list:
    """The check before the page is ready: 15 rows, one with 10 steps, one that 8 others wait for."""
    ten = ("A row with ten steps", [f"Step number {n}" for n in range(1, 11)],
           [(f"Piece {n} of the long row", "w" if n < 4 else "q", n, n) for n in range(1, 11)], [])
    hub = ("The row others wait for", ["Core"], [("The core piece of everything", "b", 1, 5)], [])
    waiting = [(f"Waits for the core, number {n}", ["Use it"],
                [(f"Follow the core {n}, a task name long enough to wrap twice in its box", "q", 1, 6)],
                ["The row others wait for"]) for n in range(1, 9)]
    others = [(f"Other row {n}", ["Do it"], [(f"Other piece {n}", "w", 1, n)], []) for n in range(1, 6)]
    return [ten, hub, *waiting, *others]


def seed(db_path: Path, data_dir: Path, phases: list[tuple[str, list]] | None = None,
         repo: Path | None = None) -> None:
    """Replace the demo roadmap with `phases` (name, rows), in `repo`'s roadmap.yaml too: a move rewrites that file."""
    phases = phases or [("Take a ticket by e-mail", DONE), ("Answer from one page", OPEN)]
    conn = db.connect(db_path)
    for table in ("milestone", "roadmap_item", "task", "spec", "approval", "scenario_set"):
        conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (DEMO_ID,))
    # No start of a task while a test looks: a failed start would turn its box to "blocked".
    conn.execute("INSERT OR REPLACE INTO dispatch_state VALUES (?, 'po', 'reading the plan', 't')", (DEMO_ID,))
    ids: dict[str, str] = {}
    tid = 100  # past the demo's own tasks: a start the server has queued for one of them must not reach ours
    for pos, (phase, rows) in enumerate(phases):
        mid = f"M{pos + 1}"
        conn.execute("INSERT INTO milestone (project_id, id, name, position) VALUES (?,?,?,?)", (DEMO_ID, mid, phase, pos))
        for n, (title, steps, tasks, after) in enumerate(rows):
            iid = ids[title] = f"R-{len(ids) + 1}"
            conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path, after_items,"
                         " criteria_names) VALUES (?,?,?,?,?,?,?,?)",
                         (DEMO_ID, iid, mid, title, n, f"specs/{iid}.md", json.dumps([ids[a] for a in after]),
                          json.dumps({str(i): s for i, s in enumerate(steps, 1)})))
            body = "\n".join(f"{i}. {s} works." for i, s in enumerate(steps, 1))
            conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES (?,?,?,'approved')", (DEMO_ID, iid, body))
            proven = set()
            for name, state, step, column in tasks:
                tid += 1
                status = {"w": "done", "u": "done", "b": "building", "q": "ready", "x": "stuck"}[state]
                conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, status, branch, created_by,"
                             " created_at, owns, covers) VALUES (?,?,?,?,'build',?,?,?,'planner','t',?,?)",
                             (DEMO_ID, f"T-{tid}", db.new_uid(), iid, name, status, f"task/T-{tid}",
                              json.dumps([f"{iid}/{n}" for n in (name, *SHARES.get(name, []))]), json.dumps([step])))
                moves = [("building", 2 * column)] if state in "wubx" else []
                moves += [("done", 2 * column + 1)] if state in "wu" else []
                for to, at in moves:
                    ts = f"2026-01-01T00:{at:02d}:00Z"
                    conn.execute("INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type,"
                                 " object_id, detail, created_at) VALUES (?,?,?,'moshpit','m','changed task status',"
                                 "'task',?,?,?)", (db.new_uid(), DEMO_ID, ts, f"T-{tid}", json.dumps({"to": to}), ts))
                if state == "w":
                    proven.add(step)
            if proven:
                scenarios = [{"id": f"S{i}", "title": "t", "covers": [i]} for i in sorted(proven)]
                conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, updated_at)"
                             " VALUES (?,?,'approved',?,'t')", (DEMO_ID, iid, json.dumps(scenarios)))
                for i in proven:
                    run = data_dir / "evidence" / DEMO_ID / iid / f"S{i}" / "run-1"
                    run.mkdir(parents=True, exist_ok=True)
                    (run / "result.json").write_text(json.dumps(
                        {"outcome": "pass", "ran_at": "t", "message": "", "task_id": "x"}))
    if repo:
        doc = {"milestones": [{"id": m["id"], "name": m["name"], "items": [
            {"id": i["id"], "title": i["title"]} for i in conn.execute(
                "SELECT id, title FROM roadmap_item WHERE project_id = ? AND milestone_id = ? ORDER BY position", (DEMO_ID, m["id"]))]}
            for m in conn.execute("SELECT id, name FROM milestone WHERE project_id = ? ORDER BY position", (DEMO_ID,)).fetchall()]}
        (repo / ".moshpit").mkdir(exist_ok=True)
        (repo / ".moshpit/roadmap.yaml").write_text(json.dumps(doc))
    conn.commit()
    conn.close()
