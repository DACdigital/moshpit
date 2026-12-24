"""The project page shows each task whose last push did not happen, with the reason, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest
import yaml

from moshpit import audit, db
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

BLOCK = "section[aria-label='Not pushed']"
KILLED = "Not pushed: the project is stopped. Start the lead to push again."


def row(conn, tid, outcome, code, text):
    audit.record(conn, DEMO_ID, "forge push", "task", tid, {"outcome": outcome, "code": code, "text": text},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()


@pytest.mark.parametrize("width", [390, 1280])
def test_the_reason_shows_on_the_project_page_and_goes_away_after_the_next_push(browser, app_url, tmp_path, width):  # noqa: F811
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({DEMO_ID: {"push": {
        "remote": "git@forge.invalid:o/r.git", "key": "~/fake", "branches": ["task/*"], "task_branches": True}}}))
    conn.execute("UPDATE task SET status = 'review' WHERE id = (SELECT id FROM task WHERE project_id = ? ORDER BY rowid LIMIT 1)",
                 (DEMO_ID,))
    tid = conn.execute("SELECT id FROM task WHERE project_id = ? ORDER BY rowid LIMIT 1", (DEMO_ID,)).fetchone()["id"]
    row(conn, tid, "skipped", "STOPPED", KILLED)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        block = page.locator(BLOCK)
        block.get_by_text(KILLED).wait_for()
        assert block.get_by_text(tid, exact=True).evaluate(  # the id stays on one line beside a long title
            "e => { const r = document.createRange(); r.selectNodeContents(e); return r.getClientRects().length }") == 1
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        row(conn, tid, "ok", "OK", "")
        page.reload()
        page.get_by_role("heading").first.wait_for()
        block.wait_for(state="detached")
    finally:
        close_page(page)
        conn.close()
