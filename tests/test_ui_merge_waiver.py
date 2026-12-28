"""The card of a task whose merge check found a red earlier scenario, in a real browser, on a phone and on a desktop: a
person says why, and the merge approval that follows lists what was let through.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit.api import create_app
from tests.test_acceptance_blame import RED_MAIN, red_on_main
from tests.test_acceptance_earlier import merge_r1, two_items  # noqa: F401 - the fixture
from tests.test_ui_acceptance_giveup import DESKTOP, PHONE, open_page
from tests.test_ui_sign_checks import DIST, browser  # noqa: F401  (fixture)
from tests.ui_server import serve

WHY = "R-0 S1 is out of date, a new scenario is planned"


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_lets_a_red_scenario_through_from_the_stuck_card(browser, two_items, viewport):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    with f.c.app.state.flow.conn() as c:  # the review step stopped on it
        c.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "ACCEPTANCE_RED_ON_MAIN", "R-0 S1 is red")
    with serve(create_app(f.c.app.state.db_path, ui_dist=DIST)) as base:
        ctx, page = open_page(browser, base, "/p/demo", viewport)
        try:
            button = page.get_by_role("button", name="Ask to merge anyway")
            assert button.is_disabled()
            card = page.get_by_role("region", name="Merge T-1 with failing scenarios").inner_text()
            assert "R-0 S1 (already failing on main)" in card
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots := os.environ.get("SHOTS"):
                page.screenshot(path=f"{shots}/card-{viewport['width']}.png", full_page=True)
            page.get_by_label("may merge with them failing").fill(WHY)
            button.click()
            said = page.get_by_text("A person let these scenarios of earlier items fail")
            said.wait_for()
            assert f"R-0 S1, already failing on main ({WHY})" in said.inner_text()
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots:
                page.screenshot(path=f"{shots}/approval-{viewport['width']}.png", full_page=True)
        finally:
            ctx.close()
