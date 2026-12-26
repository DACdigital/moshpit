"""An open business question or proposal is answered in the inbox, so Your move points there and never calls it a
backstage pass: the Approvals screen lists neither."""

import pytest

from moshpit.events import EventBus
from moshpit.flow import next_action
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def raise_(conn, gate, title, **payload):
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'analyst' LIMIT 1").fetchone()["id"]
    return approvals.raise_gate(conn, EventBus(), "demo", gate, title, agent_id=agent, payload=payload).approval


def move(conn, pid):
    return next_action.compute(conn, pid)["action"]


@pytest.mark.parametrize("blocking", [True, False])
def test_a_business_question_is_named_and_answered_in_the_inbox(conn, pid, blocking):
    raise_(conn, "question", "PO: colour", question="Which colour is the button?", blocking=blocking)
    act = move(conn, pid)
    assert (act["kind"], act["screen"], act["count"]) == ("answer", "inbox", 1)
    assert act["title"] == "Answer 1 analyst question" and "Which colour is the button?" in act["detail"]


def test_a_proposal_is_decided_in_the_inbox(conn, pid):
    raise_(conn, "proposal", "Cut the export", summary="Cut it")
    act = move(conn, pid)
    assert (act["kind"], act["screen"], act["count"]) == ("approve", "inbox", 1)
    assert act["title"] == "Decide 1 proposal" and "Cut the export" in act["detail"]


def test_a_pass_counts_no_inbox_card_and_a_blocking_question_comes_first(conn, pid):
    raise_(conn, "merge", "Merge T-1")
    raise_(conn, "proposal", "Cut the export")
    raise_(conn, "question", "PO: later", question="Later?", blocking=False)
    act = move(conn, pid)
    assert (act["screen"], act["title"]) == ("approvals", "Check 1 backstage pass")
    raise_(conn, "question", "PO: now", question="Now?", blocking=True)
    act = move(conn, pid)
    assert (act["screen"], act["count"]) == ("inbox", 2) and "Now?" in act["detail"]


def test_a_question_the_lead_holds_is_not_the_persons_move(conn, pid):
    a = raise_(conn, "question", "PO: lead", question="Lead?", blocking=True)
    conn.execute("UPDATE approval SET mode = 'lead' WHERE project_id = 'demo' AND id = ?", (a["id"],))
    conn.commit()
    assert move(conn, pid)["screen"] != "inbox"
