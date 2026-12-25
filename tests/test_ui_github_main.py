"""The card for a change of the project's setup that comes from GitHub's main, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.gates import approvals
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

SHA = "c0ffee" * 6 + "abcd"
TITLE = "Take the change of the project setup from GitHub's main"


@pytest.mark.parametrize("width", [390, 1280])
def test_the_card_shows_the_change_and_where_to_read_the_rest(browser, app_url, tmp_path, width):  # noqa: F811
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    approvals.raise_gate(conn, None, DEMO_ID, "merge", TITLE, payload={
        "github_main": SHA, "main_head": "b" * 40, "config_changed": [".mcp.json"], "config_digest": "d",
        "config_diff": "diff --git a/.mcp.json b/.mcp.json\n+a new line of the setup\n", "config_cut": [".mcp.json"],
        "config_hidden": []})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article", has_text=TITLE)
        card.get_by_text("a new line of the setup").wait_for()
        text = card.inner_text()
        assert "edits files that decide what the agents are told" in text and ".mcp.json" in text
        assert f"on GitHub's main (commit {SHA[:12]})" in text and "undefined" not in text
        assert card.get_by_role("button", name="Approve").count() == 1
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        conn.close()
