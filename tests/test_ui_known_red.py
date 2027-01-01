"""The home page of a project with red tests on main: a person accepts the list, and a merge card says how many tests
were left out. A real server and browser. Skipped when playwright, a browser or ui/dist is missing."""

import json
import os
from pathlib import Path

import pytest

from tests.command_store import set_command
from tests.test_ui_resume import DESKTOP, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.test_ui_start_planning import base, open_home, served  # noqa: F401  (fixtures)
from tests.ui_routes import close_page

NAMES = ["tests/test_pay.py::test_sum", "tests/test_pay.py::test_rounding_of_a_very_long_amount[-0.005-EUR]"]


def seed(e):
    set_command(e.conn, "test", "pytest -q")
    e.conn.execute("INSERT INTO first_test_run (project_id, commit_sha, command, outcome, runner, red_tests, log_tail,"
                   " ran_at) VALUES ('demo', ?, 'pytest -q', 'red', 'pytest', ?, '', '2026-01-01T00:00:00Z')",
                   ("a" * 40, json.dumps(NAMES)))
    e.conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                   " created_at) VALUES ('demo', 'AP-90', 'u-90', 'merge', 'Merge T-1', ?, 'human', 'human', 'open',"
                   " '2026-01-01T00:00:00Z')", (json.dumps({"merged_with_main": "tests pass", "red_left_out": NAMES}),))
    e.conn.commit()


def picture(page, name):
    if folder := os.environ.get("MOSHPIT_SHOTS"):
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_person_accepts_the_list_and_the_merge_card_says_what_was_left_out(browser, served, viewport):  # noqa: F811
    base, e, _app = served  # noqa: F811
    seed(e)
    page = open_home(browser, base, viewport)
    box = page.get_by_role("region", name="Tests that were already red")
    box.get_by_text("Show the names").click()
    assert box.get_by_role("listitem").all_inner_texts() == NAMES
    merge = page.get_by_role("list", name="Checks of the merged code")
    merge.get_by_text("passed, but 2 tests are still red, as before").wait_for()
    merge.get_by_text("Show the names").click()
    assert merge.get_by_text(NAMES[0]).is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    picture(page, f"known-red-{viewport['width']}")
    box.get_by_role("button", name="Accept this list").click()
    box.wait_for(state="detached")
    assert json.loads(e.conn.execute("SELECT names FROM red_accept").fetchone()[0]) == sorted(NAMES)
    close_page(page)
