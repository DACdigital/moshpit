""""Where next?" is the next step of a project whose built code is signed: in Build, nothing planned, nothing
running, no round open, no wish held. Each operand of that rule has a flip here: the card yields to the work that
is really there."""

import pytest

from moshpit.flow import next_action
from moshpit.sync import sync_project
from moshpit.template import write_template


@pytest.fixture
def pid(conn, repo):
    """A project in Build whose built code is signed and has nothing yet: the state the rule is for."""
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                 " VALUES ('invoice-desk', 'Invoice desk', ?, 'signed', 'main', ?, '2026-12-30T00:00:00+00:00')",
                 (str(repo), "a" * 40))
    conn.commit()
    return "demo"


def move(conn, pid):
    return next_action.compute(conn, pid)["action"]


def test_where_next_is_the_move_for_a_project_whose_code_is_signed(conn, pid):
    act = move(conn, pid)
    assert (act["kind"], act["screen"], act["title"], act["primary"]) == \
        ("where_next", "where-next", "Where next?", "Open")
    assert act["detail"] == "The lead proposes directions from what it read. You pick, and nothing is built until you do."


def test_a_project_that_did_not_come_in_with_code_gets_no_where_next(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.commit()
    assert move(conn, "demo")["kind"] != "where_next"  # no attach row: nothing was read, nothing to propose from


def test_a_phase_before_build_gets_no_where_next(conn, pid):
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = 'demo'")
    # stage "working": the discovery cards cover not_started and ready, so with this stage only the phase guard
    # keeps the "Where next?" rule away
    conn.execute("INSERT INTO discovery (project_id, stage, updated_at)"
                 " VALUES ('demo', 'working', '2026-12-30T00:00:00+00:00')"
                 " ON CONFLICT(project_id) DO UPDATE SET stage = 'working'")
    conn.commit()
    got = move(conn, pid)
    assert got is None or got["kind"] != "where_next"


def test_a_running_agent_gets_no_where_next(conn, pid):
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' LIMIT 1").fetchone()["id"]
    conn.execute("UPDATE agent SET status = 'running' WHERE id = ?", (agent,))
    conn.commit()
    assert move(conn, pid)["kind"] != "where_next"  # work in progress: the card is about the work


def test_an_autonomous_project_gets_no_where_next(conn, pid):
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    conn.commit()
    assert move(conn, pid)["kind"] != "where_next"


def test_a_planned_roadmap_gets_no_where_next(conn, pid):
    conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                 " VALUES ('demo', 'R1', 'M1', 'The first change', 1, '.moshpit/roadmap/M1/R1/spec.md')")
    conn.commit()
    assert move(conn, pid)["kind"] != "where_next"


def test_an_open_round_gets_no_where_next(conn, pid):
    conn.execute("INSERT INTO milestone_round (project_id, number, milestone_id, status, seen, created_at, updated_at)"
                 " VALUES ('demo', 1, 'M1', 'questions', '{}', '2026-12-30T00:00:00+00:00', '2026-12-30T00:00:00+00:00')")
    conn.commit()
    assert move(conn, pid)["kind"] != "where_next"


def test_a_reading_that_was_skipped_gets_no_where_next(conn, pid):
    """Home offers the page once the built code is signed. A skipped reading reaches it from the roadmap instead."""
    conn.execute("UPDATE attach SET state = 'skipped' WHERE id = 'invoice-desk'")
    conn.commit()
    assert move(conn, pid)["kind"] != "where_next"


def test_a_wish_held_gets_no_where_next(conn, pid):
    """The person wrote a wish on the start page: the first planning card carries it to the planner, so the card waits."""
    conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at)"
                 " VALUES ('n-wish', 'demo', 'a wish for later', '/attach', 'person', '2026-12-30T00:00:00+00:00')")
    conn.commit()
    got = move(conn, pid)
    assert got is None or got["kind"] != "where_next"
