"""The All projects screen lists a folder that has not started yet: its name links to the attach page and a chip
says "Not started yet". The empty state ("No tour dates yet") stays away while such a folder is listed, and the
page does not scroll sideways. Checked at phone and desktop width.

Skipped when playwright, a browser or ui/dist is missing."""

import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from moshpit import db
from tests.conftest import init_repo, run_git
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
FOLDER = "invoice-desk"
NAME = "Invoice desk"

# Screenshots: the tests always run; PNGs are written only when MOSHPIT_SHOTS points at a folder.
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("not-started")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "code")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                     " VALUES (?,?,?,?,?,?,'2026-12-31T00:00:00+00:00')",
                     (FOLDER, NAME, str(repo), "looking", "main", commit))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield base


def sideways(page) -> int:
    return page.evaluate("document.scrollingElement.scrollWidth - innerWidth")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_all_projects_lists_a_folder_that_has_not_started(browser, server, viewport):
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    try:
        page.goto(f"{server}/#/")
        page.get_by_role("heading", name="All projects").wait_for()
        name = page.get_by_role("link", name=NAME)
        name.wait_for()
        expect(page.get_by_text("Not started yet")).to_be_visible()
        expect(page.get_by_text("No tour dates yet")).to_have_count(0)
        assert sideways(page) <= 0, f"the page scrolls sideways at {viewport['width']} px"
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f"not-started-{viewport['width']}.png"), full_page=True)
        name.click()
        page.wait_for_url(re.compile(rf"#/attach/{FOLDER}"))
        page.get_by_role("heading", name="Your project").wait_for()
    finally:
        close_page(page)
        ctx.close()