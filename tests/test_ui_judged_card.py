"""The merge card names the unmerged tests the check took in and the files that steer the test run, in a real browser.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from moshpit import db
from tests.test_ui_sign_checks import DIST, browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


@pytest.mark.parametrize("size", SIZES)
def test_the_merge_card_names_the_tests_and_the_files_that_steer_them(browser, tmp_path, size):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "db" / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    payload = {"branch": "task/T-2", "head": "a" * 40, "tests_with": {"task": "T-9", "commit": "b" * 40},
               "test_setup": ["conftest.py", "tests/conftest.py"], "tests_outside": ["helper.py"]}
    conn.execute("UPDATE approval SET payload = ? WHERE project_id = ? AND gate = 'merge'", (json.dumps(payload), DEMO_ID))
    conn.commit()
    conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        page = browser.new_page(viewport=SIZES[size])
        try:
            page.goto(f"{base}/#/p/{DEMO_ID}/approvals")
            card = page.locator("article.pass", has_text="Merge task T-2")
            card.get_by_text("Checked with the acceptance tests of T-9, which were not on main yet.").wait_for()
            card.get_by_text("Changes files that steer the test run: conftest.py, tests/conftest.py").wait_for()
            card.get_by_text("The tests also change files outside tests/acceptance, which this merge does not bring: "
                             "helper.py").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        finally:
            close_page(page)
