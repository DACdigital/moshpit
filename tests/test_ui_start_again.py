"""The home page offers "Start it again" for a stuck task that nothing asks about, on a phone and a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit import db
from tests.test_ui_card_buttons import SIZES
from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page


def _build_with_nothing_asked(tmp_path):
    """The demo project at Build with no open approval: T-1 is stuck and nothing takes it on."""
    conn = db.connect(tmp_path / "db" / "m.db")
    try:
        conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (DEMO_ID,))
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE project_id = ?", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_start_it_again_takes_the_stuck_task_on(browser, served, tmp_path, size):  # noqa: F811
    url, _ = served
    _build_with_nothing_asked(tmp_path)
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}")
        button = page.get_by_role("button", name="Start it again")
        button.wait_for()
        button.scroll_into_view_if_needed()
        box = button.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= SIZES[size]["width"]
        if shots := os.environ.get("SHOTS"):
            page.screenshot(path=f"{shots}/start-again-{size}.png")
        with page.expect_response("**/tasks/T-1/restart") as answer:
            button.click()
        assert answer.value.ok
        conn = db.connect(tmp_path / "db" / "m.db")
        try:
            assert conn.execute("SELECT 1 FROM audit_event WHERE action = 'task restarted' AND object_id = 'T-1'").fetchone()
        finally:
            conn.close()
    finally:
        close_page(page)
