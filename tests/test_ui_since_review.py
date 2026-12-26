"""The merge card shows what changed since the review, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.gates import approvals
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

TITLE = "Merge the task with a later commit"
CHANGES = {"files": ["src/late.py"], "diff": "diff --git a/src/late.py b/src/late.py\n+a line from after the review\n",
           "cut": ["src/long.py"], "hidden": [], "reviewed": "a" * 40}


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("since, shown, absent", [
    (CHANGES, ["Changed since the review: src/late.py", "a line from after the review", "Not shown in full: src/long.py"],
     "could not be worked out"),
    ({"files": ["src/a.py"], "diff": "", "cut": [], "hidden": [], "solved": ["src/a.py"], "reviewed": "a" * 40},
     ["Changed since the review: src/a.py", "A conflict with main was solved by hand: src/a.py"], "Changes since the review"),
    ({"unknown": True, "reviewed": None}, ["What changed since the review could not be worked out"], "Changes since the review"),
    (None, [], "since the review"),
], ids=["changes", "solved", "unknown", "nothing"])
def test_the_card_shows_what_changed_since_the_review(browser, app_url, tmp_path, width, since, shown, absent):  # noqa: F811
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    approvals.raise_gate(conn, None, DEMO_ID, "merge", TITLE, payload={
        "head": "c" * 40, "main_head": "b" * 40, "branch": "task/T-1", "reviewed": True, **({"since_review": since} if since else {})})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article", has_text=TITLE)
        card.get_by_role("button", name="Approve").wait_for()
        text = card.inner_text()
        assert [s for s in shown if s not in text] == [] and absent not in text and "undefined" not in text
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        conn.close()
