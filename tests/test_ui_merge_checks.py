"""The merge card says what ran on the merged code, in a real browser, on a phone and on a desktop. Set
MERGE_CARD_PICTURES to a folder to keep a picture of each.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import os

import pytest

from moshpit import db
from tests.test_ui_merge_result import SIZES, served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

PAYLOAD = {"branch": "task/T-2", "merged_with_main": "tests pass", "acceptance": [
    {"item": "R-2", "passed": 19, "total": 19, "own": True}, {"item": "R-1", "passed": 15, "total": 15},
    {"item": "R-3", "passed": 0, "total": 1, "waiting": ["T-80"]}]}


@pytest.mark.parametrize("size", SIZES)
def test_the_card_lists_the_project_tests_and_each_item(browser, served, tmp_path, size):  # noqa: F811
    url, _ = served
    with db.connect(tmp_path / "db" / "m.db") as conn:
        conn.execute("UPDATE approval SET payload = ? WHERE project_id = ? AND gate = 'merge'",
                     (json.dumps(PAYLOAD), DEMO_ID))
        conn.commit()
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        checks = page.get_by_role("list", name="Checks of the merged code")
        checks.wait_for()
        assert checks.get_by_role("listitem").all_inner_texts() == [
            "Project tests: passed", "Acceptance R-2 (this task): 19 of 19 passed", "Acceptance R-1: 15 of 15 passed",
            "Acceptance R-3: not due yet. Runs when its last code task merges (waiting for T-80)."]
        assert checks.get_by_role("link", name="R-1").get_attribute("href").endswith(f"/p/{DEMO_ID}/outcomes/R-1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if folder := os.environ.get("MERGE_CARD_PICTURES"):
            page.locator("article.pass", has=checks).screenshot(path=f"{folder}/merge-card-{size}.png")
    finally:
        close_page(page)
