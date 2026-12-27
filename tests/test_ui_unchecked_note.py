"""The project page and the merge card say quietly that no acceptance check runs, with the way to the Crew page, on a
phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.test_ui_questions import browser, serve  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

LINE = "Acceptance is not checked: no agent has the po-agent role."
SPEC = "No acceptance check for R-1: the spec has no criteria."


@pytest.mark.parametrize("width", [390, 1280])
def test_the_line_is_on_the_project_page_and_on_the_merge_card(serve, browser, width):  # noqa: F811
    url, path, _ = serve([])
    conn = db.connect(path)
    conn.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'po-agent'")
    conn.commit()
    approvals.raise_gate(conn, EventBus(), DEMO_ID, "merge", "Merge the sum", role="backend-dev",
                         payload={"branch": "task/T-1", "unchecked": [{"text": LINE, "crew": True}, {"text": SPEC, "crew": False}]})
    conn.close()
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}")
        card = page.get_by_role("article", name="Merge: Merge the sum").get_by_role("note").filter(has_text=LINE)
        card.wait_for()  # the home page shows the merge card too, under the project's own line
        page.wait_for_function("t => [...document.querySelectorAll('[role=note]')].filter(n => n.textContent.includes(t)).length === 2", arg=LINE)
        assert page.get_by_role("note").filter(has_text=SPEC).get_by_role("link").count() == 0
        page.get_by_role("note").filter(has_text=LINE).first.get_by_role("link", name="Add an agent").click()
        page.wait_for_url(f"**/p/{DEMO_ID}/crew")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        card.get_by_role("link", name="Add an agent").click()
        page.wait_for_url(f"**/p/{DEMO_ID}/crew")
    finally:
        close_page(page)
