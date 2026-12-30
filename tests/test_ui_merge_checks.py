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
    {"item": "R-2", "passed": 19, "total": 19, "own": True}, {"item": "R-1", "passed": 14, "total": 15, "waived": 1},
    {"item": "R-3", "passed": 0, "total": 1, "waiting": ["T-80"]},
    {"item": "R-4", "passed": 0, "total": 1, "waiting": []}]}


def set_payload(tmp_path, obj):
    with db.connect(tmp_path / "db" / "m.db") as conn:
        conn.execute("UPDATE approval SET payload = ? WHERE project_id = ? AND gate = 'merge'",
                     (json.dumps(obj), DEMO_ID))
        conn.commit()


@pytest.mark.parametrize("size", SIZES)
def test_the_card_lists_the_project_tests_and_each_item(browser, served, tmp_path, size):
    url, _ = served
    set_payload(tmp_path, PAYLOAD)
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        checks = page.get_by_role("list", name="Checks of the merged code")
        checks.wait_for()
        assert checks.get_by_role("listitem").all_inner_texts() == [
            "Project tests: passed", "Acceptance R-2 (this task): 19 of 19 passed", "Acceptance R-1: 14 of 15 passed, 1 waived",
            "Acceptance R-3: not due yet. Runs when its last code task merges (waiting for T-80).",
            "Acceptance R-4: No open task builds this item, so these tests will not run on their own."]
        assert checks.get_by_role("link", name="R-1").get_attribute("href").endswith(f"/p/{DEMO_ID}/outcomes/R-1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if folder := os.environ.get("MERGE_CARD_PICTURES"):
            page.locator("article.pass", has=checks).screenshot(path=f"{folder}/merge-card-{size}.png")
    finally:
        close_page(page)


def test_the_card_renders_only_what_its_payload_tells(browser, served, tmp_path):
    """The card shows what the payload carries: item lines without a merge verdict, nothing at all when the
    payload is empty, no item lines when acceptance is not a list, and the project line only for the verdict
    "tests pass"."""
    url, _ = served
    page = browser.new_page(viewport=SIZES["desktop"])
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        set_payload(tmp_path, {"acceptance": [{"item": "R-1", "passed": 15, "total": 15}]})
        page.reload()
        checks = page.get_by_role("list", name="Checks of the merged code")
        checks.wait_for()
        assert checks.get_by_role("listitem").all_inner_texts() == ["Acceptance R-1: 15 of 15 passed"]
        set_payload(tmp_path, {})
        page.reload()
        page.locator("article.pass").first.wait_for()
        assert page.get_by_role("list", name="Checks of the merged code").count() == 0
        set_payload(tmp_path, {"merged_with_main": "tests pass", "acceptance": "no"})
        page.reload()
        checks = page.get_by_role("list", name="Checks of the merged code")
        checks.wait_for()
        assert checks.get_by_role("listitem").all_inner_texts() == ["Project tests: passed"]
        set_payload(tmp_path, {"merged_with_main": "merged", "acceptance": []})  # a verdict that is not "tests pass"
        page.reload()
        checks = page.get_by_role("list", name="Checks of the merged code")
        checks.wait_for(state="attached")  # an empty list has no box to be visible in
        assert checks.get_by_role("listitem").all_inner_texts() == []
    finally:
        close_page(page)