"""Your move points to the Open questions screen whenever an agent question waits and nothing else holds the work,
whoever asked and in any phase. A blocking PO question comes before them: it is answered in the inbox."""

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


def ask_list(conn, role):
    """The AskUserQuestion shape: one stuck approval carrying a `questions` list (as workers/claude.py raises it)."""
    return approvals.raise_gate(conn, EventBus(), "demo", "stuck", "Question: ask", role=role,
                                agent_id=agent_of(conn, role),
                                payload={"questions": [{"text": f"{role} question?", "multi": False,
                                                        "options": ["yes", "no"]}]}).approval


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


@pytest.mark.parametrize("n", [1, 2])
def test_a_questions_list_approval_points_to_open_questions(conn, pid, n):
    for _ in range(n):
        ask_list(conn, "backend-dev")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "answer" and act["screen"] == "questions" and act["count"] == n
    assert act["primary"] == "Answer" and str(n) in act["title"]


def test_a_questions_list_counts_with_single_questions_and_is_not_a_blocker(conn, pid):
    ask(conn, "analyst", 2)
    ask_list(conn, "backend-dev")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "answer" and act["screen"] == "questions" and act["count"] == 3


KEPT = "An answer you give later is kept as a decision and changes no finished work by itself."
GOES_ON = {1: f"The crew goes on with its suggested answer. {KEPT}", 2: f"The crew goes on with its suggested answers. {KEPT}"}
WAITS = "The crew is waiting for your answer."


@pytest.mark.parametrize("n", [1, 2])
def test_numbered_questions_say_the_crew_goes_on_with_its_suggestion(conn, pid, n):
    ask(conn, "backend-dev", n)
    assert next_action.compute(conn, pid)["action"]["detail"] == GOES_ON[n]


def ask_po(conn, blocking):
    made = approvals.raise_gate(conn, EventBus(), "demo", "question", "Which name?", agent_id=agent_of(conn, "analyst"),
                                payload={"question": "Which name?", "blocking": blocking}).approval
    assert made["mode"] == "human"


def test_a_po_question_that_blocks_nothing_leaves_the_crew_going_on(conn, pid):
    ask(conn, "backend-dev", 2)
    ask_po(conn, False)
    assert next_action.compute(conn, pid)["action"]["detail"] == GOES_ON[2]


@pytest.mark.parametrize("holding", ["unnumbered", "list"])
def test_a_question_an_agent_waits_for_keeps_the_waiting_line(conn, pid, holding):
    ask(conn, "analyst", 2)
    if holding == "list":
        ask_list(conn, "backend-dev")
    else:
        ask(conn, "backend-dev", 1, numbered=False)
    assert next_action.compute(conn, pid)["action"]["detail"] == WAITS


def test_a_blocking_po_question_takes_the_card_to_the_inbox(conn, pid):
    """A blocking PO question stops the run that asked it and is answered in the inbox, not on the Open questions
    list, so the card names it and opens the inbox: no crew card is left to keep the waiting line on. The shapes of
    an agent question are covered in tests/test_next_action_inbox.py."""
    ask(conn, "analyst", 2)
    ask_po(conn, True)
    act = next_action.compute(conn, pid)["action"]
    assert (act["screen"], act["detail"]) == ("inbox", "Which name?")
