"""The line that says whether the work waits for an answer, in a real browser.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.lead import LeadAgent
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page
from tests.test_ui_questions import BATCH, browser, serve  # noqa: F401  (fixtures)

KEPT = "Your answer is kept as a decision for later work."


def raise_po(path, role, *, blocking, task_id=None, recommendation="Blue"):
    conn = db.connect(path)
    try:
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = ? LIMIT 1",
                             (DEMO_ID, role)).fetchone()["id"]
        approvals.raise_gate(conn, EventBus(), DEMO_ID, "question", "PO: colour?", role=role, task_id=task_id,
                             agent_id=agent, payload={"question": "Which colour?", "blocking": blocking,
                                                      "recommendation": recommendation, "kind": "legal"})
    finally:
        conn.close()


@pytest.mark.parametrize("role, over, line", [
    ("backend-dev", {"blocking": True, "task_id": "T-1"}, "The task waits for your answer."),
    ("analyst", {"blocking": True}, "Discovery waits for your answer."),
    ("designer", {"blocking": True}, "Design waits for your answer."),
    ("analyst", {"blocking": False}, f"Work goes on with the suggestion. {KEPT}"),
    ("analyst", {"blocking": False, "recommendation": ""}, f"Work goes on without waiting. {KEPT}"),
], ids=["task", "discovery", "design", "suggestion", "no-suggestion"])
def test_a_business_question_says_what_the_work_does(serve, browser, role, over, line):  # noqa: F811
    url, path, _ = serve([])
    raise_po(path, role, **over)
    page = browser.new_page()
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/inbox")
        page.locator("article.pass").get_by_text(line).wait_for()
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.get_by_role("note").get_by_text(line).wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("batch, plain, line", [
    (BATCH[:1], (), f"Work goes on with the suggestion. {KEPT}"),
    ([], ("Which one?",), "The agent waits 4 minutes for your answer, then it may go on with other work."),
], ids=["batch", "ask"])
def test_an_agent_question_says_what_the_work_does(serve, browser, batch, plain, line):  # noqa: F811
    url, _, _ = serve(batch, plain=plain)
    page = browser.new_page()
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/questions")
        page.locator("article.pass").get_by_text(line).wait_for()
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.get_by_role("note").get_by_text(line).wait_for()
    finally:
        close_page(page)


def end_the_asking_run(path, role):
    """Give the open questions to an agent of this role whose run has ended."""
    conn = db.connect(path)
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = ? LIMIT 1",
                         (DEMO_ID, role)).fetchone()["id"]
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, ended_at, started_at, created_at)"
                 " VALUES (?,'R-over',?,?,'build','finished',?,?,?)",
                 (DEMO_ID, db.new_uid(), agent, db.now(), db.now(), db.now()))
    conn.execute("UPDATE approval SET run_id = 'R-over', agent_id = ? WHERE project_id = ? AND status = 'open'",
                 (agent, DEMO_ID))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("role, batch, plain, line", [
    ("planner", BATCH[:1], (), "The planner's run has ended. A different answer starts it again."),
    ("backend-dev", BATCH[:1], (), f"The run that asked has ended. {KEPT}"),
    ("planner", [], ("Which one?",), f"The run that asked has ended. {KEPT}"),
], ids=["planner-numbered", "other-role", "planner-plain"])
def test_a_question_of_an_ended_run_says_so(serve, browser, role, batch, plain, line):  # noqa: F811
    url, path, _ = serve(batch, plain=plain)
    end_the_asking_run(path, role)
    page = browser.new_page()
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/questions")
        page.locator("article.pass").get_by_text(line).wait_for()
    finally:
        close_page(page)


def test_a_planners_business_question_of_an_ended_run_says_so(serve, browser):  # noqa: F811
    url, path, _ = serve([])
    raise_po(path, "planner", blocking=False)
    end_the_asking_run(path, "planner")
    page = browser.new_page()
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/inbox")
        page.locator("article.pass").get_by_text("The planner's run has ended. A different answer starts it again.").wait_for()
    finally:
        close_page(page)


def test_a_question_the_lead_holds_says_nothing_about_a_wait(serve, browser, monkeypatch):  # noqa: F811
    # no lead can run here: without this the server may hand the question to the person while the page opens
    monkeypatch.setattr(LeadAgent, "escalate_run_ended", lambda *a, **k: [])
    url, path, _ = serve([])
    raise_po(path, "analyst", blocking=True)
    conn = db.connect(path)
    conn.execute("UPDATE approval SET mode = 'lead' WHERE project_id = ? AND status = 'open'", (DEMO_ID,))
    conn.commit()
    conn.close()
    page = browser.new_page()
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/inbox")
        page.locator("article.pass").first.wait_for()
        assert page.locator("article.pass").get_by_text(re.compile("(waits for|until) you")).all_inner_texts() == []
    finally:
        close_page(page)
