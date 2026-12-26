"""The home card's buttons for a merge that waits for the acceptance check, in a real browser at phone and desktop width.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit import audit, db
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page
from tests.test_ui_questions import browser, serve  # noqa: F401  (fixtures)

WIDTHS = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 900}}


def waits(path, status, test_task_status=None):
    """A builder task T-90 of R-90 whose scenarios are `status`."""
    conn = db.connect(path)
    try:
        for tid, role, state in (("T-90", "backend-dev", "review"), ("T-91", "test-agent", test_task_status)):
            if state:
                conn.execute("INSERT INTO task (project_id, id, uid, phase_id, item_id, title, status, role_id, branch,"
                             " created_by, created_at, owns) VALUES (?, ?, ?, 'build', 'R-90', 'Add sum', ?, ?, ?, 'test',"
                             " '2026-01-01T00:00:00Z', '[]')", (DEMO_ID, tid, f"u-{tid}", state, role, f"moshpit/{tid}"))
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?, 'R-90', 'M1', 'Add sum', 90, '.moshpit/specs/R-90.md')", (DEMO_ID,))
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, test_task_id, updated_at)"
                     " VALUES (?, 'R-90', ?, ?, '2026-01-01T00:00:00Z')",
                     (DEMO_ID, status, "T-91" if test_task_status else None))
        if status == "writing":
            audit.record(conn, DEMO_ID, "po-agent gave up", "scenarios", "R-90", {"restarts": 3},
                         actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    finally:
        conn.close()


def open_home(serve, browser, width, *state):  # noqa: F811
    url, path, _ = serve([])
    waits(path, *state)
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
    page, _ = open_home(serve, browser, width, "writing")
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


@pytest.mark.parametrize("width", WIDTHS)
def test_the_card_of_cancelled_tests_waives_with_a_note(serve, browser, width):  # noqa: F811
    page, _ = open_home(serve, browser, width, "approved", "cancelled")
    try:
        card = page.get_by_role("region", name="Your move")
        card.get_by_role("heading", name="The acceptance tests of R-90 were cancelled").wait_for()
        button = page.get_by_role("button", name="Waive the acceptance")
        assert button.is_disabled() and fits(page)
        page.get_by_label("Why R-90 may merge without acceptance tests").fill("Checked by hand.")
        shot(page, f"waive-{width}")
        button.click()
        card.get_by_role("heading", name="The acceptance tests of R-90 were cancelled").wait_for(state="detached")
    finally:
        close_page(page)
