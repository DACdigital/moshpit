"""The home page of a project with red tests on main: a person accepts the list in the card that names them, and a
merge card says how many tests were left out. A real server and browser. Skipped when playwright, a browser or
ui/dist is missing."""

import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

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
    card = page.get_by_role("region", name="Tests before the first task")
    expect(card.get_by_role("listitem")).to_have_text(NAMES)
    button = card.get_by_role("button", name="Accept this list")
    expect(button).to_be_visible()
    expect(card).to_contain_text("If your test command does more after these tests, that part may not run while they are"
                                 " red, and moshpit cannot check it.")
    expect(page.get_by_role("button", name="Accept this list")).to_have_count(1)  # one card, not two
    merge = page.get_by_role("list", name="Checks of the merged code")
    merge.get_by_text("passed, but 2 tests are still red, as before").wait_for()
    merge.get_by_text("Show the names").click()
    assert merge.get_by_text(NAMES[0]).is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    picture(page, f"known-red-{viewport['width']}")
    button.click()
    expect(card).to_contain_text("You accepted these 2 tests. They may stay red.")
    expect(card.get_by_role("button")).to_have_count(0)
    assert json.loads(e.conn.execute("SELECT names FROM red_accept").fetchone()[0]) == sorted(NAMES)
    picture(page, f"known-red-accepted-{viewport['width']}")
    expect(card.get_by_role("listitem")).to_have_text(NAMES)  # the first run's list is the accepted one: said once
    e.conn.execute("UPDATE red_accept SET names = ?", (json.dumps(NAMES[:1]),))  # a merge made the other one green
    e.conn.commit()
    page.reload()
    expect(card).to_contain_text("You accepted this 1 test. It may stay red.")
    expect(card.get_by_role("list", name="Accepted tests").get_by_role("listitem")).to_have_text(NAMES[:1])
    close_page(page)
