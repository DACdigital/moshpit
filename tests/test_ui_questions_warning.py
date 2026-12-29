"""Open questions in a real browser: an answer whose decision could not be saved says so, though the card leaves
the list. The commit fails for real: a pre-commit hook that refuses it.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.decide_failures import refuse_commit_of
from tests.test_ui_questions import BATCH, DEMO_ID, browser, loaded, serve  # noqa: F401 (fixtures)
from tests.ui_routes import close_page

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

LOST = "the decision was not saved: git commit failed. The list is refreshed."


def one_question(path, made):
    return made[0]["id"]


def a_list(path, made):
    conn = db.connect(path)
    try:
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE id = ?", (made[0]["id"],))
        conn.commit()
        return approvals.raise_gate(conn, EventBus(), DEMO_ID, "stuck", "Two questions", role="backend-dev",
                                    agent_id=made[0]["agent_id"],
                                    payload={"questions": [{"question": "Which colour?"}]}).approval["id"]
    finally:
        conn.close()


def answer(page):
    page.locator("article.pass").get_by_role("textbox").fill("Blue")
    page.locator("article.pass").get_by_role("button", name="Answer").click()
    return "answered"


def reject(page):
    page.locator("article.pass").get_by_role("button", name="Reject").click()
    page.get_by_role("dialog").get_by_label("Note").fill("Not now")
    page.get_by_role("dialog").get_by_role("button", name="Reject").click()
    return "rejected"


@pytest.mark.parametrize("card, act", [(one_question, answer), (a_list, answer), (one_question, reject)],
                         ids=["answer", "list-answer", "reject"])
def test_a_decision_that_was_not_saved_is_said_on_open_questions(serve, browser, card, act):
    base, path, made = serve([BATCH[0]])
    aid = card(path, made)
    conn = db.connect(path)
    conn.execute("UPDATE approval SET run_id = 'RUN-1' WHERE id = ?", (aid,))  # a rejected batch question has a run
    conn.commit()
    conn.close()
    refuse_commit_of(path.parent / "repo", ".moshpit/decisions.md")
    page = browser.new_page()
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/questions")
        loaded(page)
        status = act(page)
        alert = page.get_by_role("alert")
        alert.filter(has_text="The list is refreshed.").wait_for()  # said once the reload is in
        assert alert.inner_text() == f"{status}, but {LOST}"
        page.locator("article.pass").wait_for(state="detached")
    finally:
        close_page(page)
