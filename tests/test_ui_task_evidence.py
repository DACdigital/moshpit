"""The builder's report on the merge card and on the task page. Skipped without playwright, a browser or ui/dist."""

import pytest

from moshpit import db
from moshpit.events import append_run_event
from moshpit.gates import approvals
from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

LONG = "python3 -m pytest tests/test_the_total_of_a_cart_with_two_codes_and_a_removed_line.py " * 3


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("task-evidence")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        conn.execute("UPDATE run SET task_id = 'T-2' WHERE project_id = ? AND id = 'R-91'", (DEMO_ID,))
        conn.commit()
        append_run_event(conn, None, DEMO_ID, "R-91", "system", {"event": "done", "summary": "Added a second code to the cart", "evidence": {
            "scenarios": [{"title": "two codes", "command": LONG, "result": "pass", "note": "with two codes"}]}})
        approvals.raise_gate(conn, None, DEMO_ID, "merge", "Merge the cart", task_id="T-2",
                             payload={"evidence": "1 scenario, 1 not found in the log"})
    finally:
        conn.close()
    with serve(create_app(tmp / "o.db", ui_dist=DIST)) as base:
        yield base


def test_the_merge_card_leads_to_the_report(site, browser):  # noqa: F811
    base = site
    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article.pass", has_text="Merge the cart")
        card.get_by_text("1 scenario, 1 not found in the log").wait_for()
        card.get_by_role("link", name="Read the report").click()
        report = page.get_by_role("region", name="What the builder ran")
        report.get_by_text("two codes", exact=True).wait_for()
        assert report.get_by_text("Note: with two codes").is_visible()
        assert report.get_by_text("Added a second code to the cart").is_visible()
        assert report.get_by_text("not found in the log").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0 and "task=T-2" in page.url
    finally:
        close_page(page)
