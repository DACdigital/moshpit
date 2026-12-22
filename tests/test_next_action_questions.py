"""Your move points to the Open questions screen whenever an agent question waits, whoever asked and in any phase."""

import pytest

from moshpit.events import EventBus
from moshpit.flow import next_action
from moshpit.gates import approvals, questions
from moshpit.sync import sync_project
from moshpit.template import write_template


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def agent_of(conn, role):
    return conn.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = ? LIMIT 1", (role,)).fetchone()["id"]


def ask(conn, role, n, numbered=True):
    agent = agent_of(conn, role)
    if numbered:
        items = questions.check_batch([{"question": f"{role} question {i}?", "why": "w", "suggested_answer": "s"}
                                       for i in range(n)])
        return questions.raise_batch(conn, EventBus(), "demo", items, role=role, agent_id=agent, run_id=None, task_id=None)
    return [approvals.raise_gate(conn, EventBus(), "demo", "stuck", f"Question: old {i}", role=role, agent_id=agent,
                                 payload={"question": f"old {i}?"}).approval for i in range(n)]


CASES = [  # (phase, role that asks, numbered, count)
    ("discovery", "analyst", True, 3), ("discovery", "architect", True, 1), ("discovery", "analyst", False, 2),
    ("design", "designer", True, 2), ("build", "backend-dev", True, 4), ("build", "backend-dev", False, 1),
]


@pytest.mark.parametrize("phase,role,numbered,count", CASES)
def test_the_answer_action_points_to_open_questions_with_the_count(conn, pid, phase, role, numbered, count):
    conn.execute("UPDATE project SET current_phase = ? WHERE id = 'demo'", (phase,))
    conn.commit()
    ask(conn, role, count, numbered)
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "answer" and act["screen"] == "questions" and act["count"] == count
    assert act["primary"] == "Answer" and str(count) in act["title"]


def test_the_count_drops_when_one_question_is_answered(conn, pid):
    made = ask(conn, "analyst", 3)
    approvals.decide(conn, EventBus(), pid, made[1]["id"], "answer", decider_kind="human", decider_id="human", answer="x")
    act = next_action.compute(conn, pid)["action"]
    assert act["screen"] == "questions" and act["count"] == 2


def test_an_agent_gate_that_blocks_still_comes_before_the_questions(conn, pid):
    ask(conn, "analyst", 2)
    approvals.raise_gate(conn, EventBus(), pid, "risky", "Allow Bash(rm x)", agent_id=agent_of(conn, "backend-dev"),
                         payload={"command": "rm x"})
    assert next_action.compute(conn, pid)["action"]["kind"] == "unblock"


def test_a_stuck_gate_with_a_questions_list_gets_the_answer_card(conn, pid):
    """The AskUserQuestion path files one stuck gate carrying a list of questions and no single `question` key.
    The card must still say Answer and point at the questions screen, not Decide on the approvals screen."""
    approvals.raise_gate(conn, EventBus(), pid, "stuck", "PO: which database?", agent_id=agent_of(conn, "analyst"),
                         payload={"questions": [{"text": "which database?", "options": ["sqlite", "postgres"]}],
                                  "kind": "how"})
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "answer" and act["screen"] == "questions" and act["count"] == 1
    assert act["primary"] == "Answer" and "1" in act["title"]


def test_a_stuck_gate_with_neither_question_key_still_gives_unblock(conn, pid):
    """A stuck gate that carries no question at all is not a crew question: it keeps the unblock card."""
    approvals.raise_gate(conn, EventBus(), pid, "stuck", "PO: gave up", agent_id=agent_of(conn, "backend-dev"),
                         payload={"reason": "task too big"})
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "unblock" and act["screen"] == "approvals" and act["primary"] == "Decide"
