"""The cards of a wanted scenario change, in a real browser, on a phone and on a desktop: the person who decides the
order reads old and new text, the reason and the quote, and reads them again on the merge approval.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit.api import create_app
from tests.scenario_change_env import NEW, QUOTE, UI, WHY, order
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_scenario_change_merge import FOLDER, NEW_TESTS, request, writes
from tests.test_ui_acceptance_giveup import DESKTOP, PHONE, open_page
from tests.test_ui_sign_checks import DIST, browser  # noqa: F401  (fixture)
from tests.ui_server import serve


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_reads_the_change_on_both_cards(browser, f, viewport):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    out = order(f)  # by the lead in a supervised project: a person decides
    with serve(create_app(f.c.app.state.db_path, ui_dist=DIST)) as base:
        ctx, page = open_page(browser, base, "/p/demo", viewport)
        try:
            card = page.get_by_role("article", name="Scenario change: Change scenarios of R-0 for T-1")
            card.wait_for()
            text = card.inner_text()
            for words in ("Negative numbers", "it returns their sum", NEW["then"], WHY, QUOTE, "no source is given"):
                assert words in text
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots := os.environ.get("SHOTS"):
                page.screenshot(path=f"{shots}/order-{viewport['width']}.png", full_page=True)
            assert card.get_by_role("button", name="Approve").is_enabled()
            # decided in the app under test: the served one has no scripted agents to do the work that follows
            f.ok(f.c.post(f"{f.p}/approvals/{out['approval_id']}/decide", json={"outcome": "approve"}, headers=UI))
            f.until(lambda: len(f.get("/tasks/T-2/checks").json()["reviews"]) > 1, "the review of the new tests")
            f.wait_task("T-2", "review")
            f.ok(request(f), 201)
            page.reload()
            merge = page.get_by_role("article", name="Merge: Merge task/T-1: Implement add()")
            merge.get_by_text("Changes scenarios of earlier items").wait_for()
            text = merge.inner_text()
            for words in ("R-0", "it returns their sum", NEW["then"], WHY, QUOTE, f"changed {FOLDER}/test_add.py"):
                assert words in text
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots:
                page.screenshot(path=f"{shots}/merge-{viewport['width']}.png", full_page=True)
        finally:
            ctx.close()
