"""The button that starts the lead after moshpit gave up restarting it, at phone and desktop width.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import audit, db
from moshpit.lead import CRASHED_GAVE_UP
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page
from tests.test_ui_questions import browser, serve  # noqa: F401  (fixtures)
from tests.waiting import until


@pytest.mark.parametrize("width, height", [(390, 844), (1280, 900)], ids=["phone", "desktop"])
def test_a_lead_given_up_on_for_crashes_has_a_start_button(serve, browser, width, height):  # noqa: F811
    url, path, _ = serve([])
    conn = db.connect(path)
    page = browser.new_page(viewport={"width": width, "height": height})
    try:
        # the demo server starts its own lead at boot, and that run fails: the give-up names it
        run = until(lambda: conn.execute("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id ="
                                         " r.agent_id JOIN project p ON p.id = r.project_id WHERE r.project_id = ? AND"
                                         " a.role_id = p.lead_role AND r.status = 'failed'", (DEMO_ID,)).fetchone(),
                    "the lead run failed")["id"]
        audit.record(conn, DEMO_ID, "gave up restarting lead", "run", run, {"reason": "crashed"},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.get_by_text(CRASHED_GAVE_UP).first.wait_for()
        page.get_by_role("button", name="Start the lead").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        conn.close()
        close_page(page)
