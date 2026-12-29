"""The card for a change of the project's setup that comes from GitHub's main, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.flow import github_main
from moshpit.gates import approvals
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

SHA = "c0ffee" * 6 + "abcd"
TITLE = "Take the change of the project setup from GitHub's main"


@pytest.fixture(autouse=True)
def no_look(monkeypatch):
    """The demo project is not on GitHub, so the look at the start of the server would close the card of the test."""
    monkeypatch.setattr(github_main, "take", lambda *args, **kw: None)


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


@pytest.mark.parametrize("width", [390, 1280])
def test_a_card_about_dependencies_names_the_files_and_where_to_read_them(browser, app_url, tmp_path, width):  # noqa: F811
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    title = "Take the change of the dependencies from GitHub's main"
    approvals.raise_gate(conn, None, DEMO_ID, "merge", title, payload={
        "github_main": SHA, "head": SHA, "main_head": "b" * 40, "github_digest": "d", "dependency_files": ["package.json"]})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article", has_text=title)
        card.get_by_text("package.json").wait_for()
        text = card.inner_text()
        assert "dependency files" in text and f"on GitHub's main (commit {SHA[:12]})" in text and "undefined" not in text
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        conn.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_the_reject_dialog_says_what_a_no_does(browser, app_url, tmp_path, width):  # noqa: F811
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    approvals.raise_gate(conn, None, DEMO_ID, "merge", TITLE, payload={
        "github_main": SHA, "head": SHA, "main_head": "b" * 40, "github_digest": "d", "dependency_files": ["package.json"]})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        page.locator("article", has_text=TITLE).get_by_role("button", name="Reject").click()
        page.get_by_text("moshpit does not ask again for the same commit").wait_for()
        assert page.get_by_text("The agent gets your note").count() == 0
    finally:
        close_page(page)
        conn.close()


def test_a_task_card_shows_the_names_cleaned_and_cut(browser, app_url, tmp_path):  # noqa: F811
    """The payload of a task's card has the names whole, because the merge compares them."""
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    title = "Merge a task with dependencies"
    names = ["raw\n\u202ename/package.json", "\u017c\u00f3\u0142w/package.json", "a" * 200, *(f"{n}/package.json" for n in range(20))]
    approvals.raise_gate(conn, None, DEMO_ID, "merge", title, payload={"branch": "task/x", "head": SHA, "dependency_files": names})
    page = browser.new_page(viewport={"width": 390, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article", has_text=title)
        card.get_by_text("raw??name/package.json").wait_for()
        text = card.inner_text()
        assert "\u017c\u00f3\u0142w/package.json" in text and "a" * 77 + "..." in text and "a" * 78 not in text
        assert "16/package.json" in text and "17/package.json" not in text and "and 3 more" in text
        assert "on the branch task/x" in text and page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        conn.close()
