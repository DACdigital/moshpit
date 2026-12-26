"""An open question says when nobody waits for its answer any more: every run that asked has ended."""

import inspect

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.runs.manager import RunManager
from tests.ui_demo import DEMO_ID, seed_demo


def ask(conn, run_id, title, gate="question"):
    return approvals.raise_gate(conn, EventBus(), DEMO_ID, gate, title, agent_id="A-05", run_id=run_id,
                                payload={"question": title, "blocking": True}).approval["id"]


def run_row(conn, run_id, ended):
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, ended_at, started_at, created_at)"
                 " VALUES (?,?,?,?,'build',?,?,?,?)",
                 (DEMO_ID, run_id, db.new_uid(), "A-05", "finished" if ended else "running",
                  db.now() if ended else None, db.now(), db.now()))
    conn.commit()


def test_only_a_question_of_runs_that_all_ended_is_marked(tmp_path):
    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    run_row(conn, "R-ended", True)
    run_row(conn, "R-live", False)
    ended, live = ask(conn, "R-ended", "Ended?", "stuck"), ask(conn, "R-live", "Live?")
    no_run, folded = ask(conn, None, "Nobody?"), ask(conn, "R-ended", "Folded?")
    conn.execute("UPDATE approval SET payload = json_set(payload, '$.folded_runs', json_array('R-live'))"
                 " WHERE project_id = ? AND id = ?", (DEMO_ID, folded))
    conn.commit()
    marked = {a["id"] for a in approvals.list_approvals(conn, DEMO_ID, "open") if a.get("asker_gone")}
    assert marked == {ended}
    assert not {live, no_run, folded} & marked
    approvals.decide(conn, EventBus(), DEMO_ID, ended, "answer", decider_kind="human", decider_id="alex", answer="x")
    assert not [a for a in approvals.list_approvals(conn, DEMO_ID) if a["id"] == ended and a.get("asker_gone")]
    conn.close()


def test_the_wait_the_card_names_is_the_one_of_the_tool():
    assert inspect.signature(RunManager).parameters["ask_wait_s"].default == 4 * 60  # ui/src/lib/waits.ts
