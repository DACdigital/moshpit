"""The home card's Try again for a merge that waits for the acceptance scenarios, in a real browser at phone and desktop width.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit import audit, db
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page
from tests.test_ui_questions import browser, serve  # noqa: F401  (fixtures)

WIDTHS = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 900}}


def waits(path):
    """A builder task T-90 of R-90 whose scenarios the po-agent was given up on."""
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO task (project_id, id, uid, phase_id, item_id, title, status, role_id, branch,"
                     " created_by, created_at, owns) VALUES (?, 'T-90', 'u90', 'build', 'R-90', 'Add sum', 'review',"
                     " 'backend-dev', 'moshpit/t-90', 'test', '2026-01-01T00:00:00Z', '[]')", (DEMO_ID,))
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, updated_at)"
                     " VALUES (?, 'R-90', 'writing', '2026-01-01T00:00:00Z')", (DEMO_ID,))
        audit.record(conn, DEMO_ID, "po-agent gave up", "scenarios", "R-90", {"restarts": 3},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    finally:
        conn.close()


def open_home(serve, browser, width):  # noqa: F811
    url, path, _ = serve([])
    waits(path)
    page = browser.new_page(viewport=WIDTHS[width])
    page.goto(f"{url}/#/p/{DEMO_ID}")
    return page, path


def shot(page, name):
    if out := os.environ.get("GIVEUP_SHOTS"):
        page.screenshot(path=f"{out}/{name}.png")


def fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("width", WIDTHS)
def test_the_card_of_a_given_up_po_agent_has_try_again(serve, browser, width):  # noqa: F811
    page, _ = open_home(serve, browser, width)
    try:
        card = page.get_by_role("region", name="Your move")
        card.get_by_role("heading", name="The PO agent gave up on T-90").wait_for()
        button = page.get_by_role("button", name="Try again")
        button.wait_for()
        assert fits(page)
        button.scroll_into_view_if_needed()
        shot(page, f"retry-{width}")
        with page.expect_request(lambda r: r.url.endswith("/acceptance/items/R-90/retry") and r.method == "POST"):
            button.click()
    finally:
        close_page(page)
