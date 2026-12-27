"""The home card of a merge that waits for scenarios nobody is writing. Skipped without playwright, a browser or ui/dist."""

import os

import pytest

from moshpit import audit, db
from moshpit.flow import acceptance
from tests.test_ui_mobile import DIST, PHONE, browser, open_page  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DESKTOP = {"width": 1280, "height": 900}


@pytest.fixture
def base_url(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "g.db", tmp_path / "repo")
    conn = db.connect(tmp_path / "g.db")
    try:
        conn.execute("UPDATE approval SET status = 'expired' WHERE project_id = ?", (DEMO_ID,))
        conn.execute("UPDATE task SET item_id = 'R-1' WHERE project_id = ? AND status = 'review'", (DEMO_ID,))
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                     " VALUES (?, 'R-1', 'M1', 'Add sum', 1, '.moshpit/specs/R-1.md')", (DEMO_ID,))
        acceptance.claim(conn, DEMO_ID, "R-1")
        conn.execute("UPDATE scenario_set SET exempt = '[]'")
        audit.record(conn, DEMO_ID, "scenarios not started", "scenarios", "R-1",
                     {"code": "BROKEN", "why": "the agent program is missing", "tries": 3, "gave_up": True},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(tmp_path / "g.db", ui_dist=DIST)) as base:
        yield base


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_can_merge_without_the_check_from_the_home_card(browser, base_url, viewport):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}", viewport)
    try:
        card = page.get_by_role("region", name="Your move")
        assert "the agent program is missing" in card.inner_text() and "3 tries" in card.inner_text()
        assert page.get_by_role("button", name="Try again").is_visible()
        button = page.get_by_role("button", name="Merge without this check")
        assert button.is_disabled()
        assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
        if shots := os.environ.get("SHOTS"):
            page.screenshot(path=f"{shots}/home-{viewport['width']}.png", full_page=True)
        page.get_by_label("may merge without acceptance tests").fill("no browser on this machine")
        button.click()
        button.wait_for(state="detached")
        assert "the agent program is missing" not in page.locator("main.content").inner_text()
    finally:
        ctx.close()


def test_a_person_can_merge_without_the_check_from_the_outcome_of_the_item(browser, base_url):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/outcomes/R-1", PHONE)
    try:
        page.get_by_label("may merge without acceptance tests").fill("no browser on this machine")
        button = page.get_by_role("button", name="Merge without this check")
        button.click()
        button.wait_for(state="detached")  # the page reloads the item: it is waived
    finally:
        ctx.close()
