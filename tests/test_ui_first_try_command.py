"""The test command moshpit found in the project's test files, on the project home: a sync offers it under
"Commands to review", the operator accepts it there or types one of their own in its place, the field to type
stands in the card alone when nothing was found, and the offer appears after a sync without the page being
reloaded. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import run_git
from tests.flow_env import commit_in
from tests.test_ui_command_review import accept, change, stored
from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.test_ui_phones import fits
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SHOTS = os.environ.get("MOSHPIT_SHOTS")  # the pictures are written only when this points at a folder
HOME = f"/p/{DEMO_ID}"
TEST_FILE = "tests/test_math.py"  # below the root: the search reads every folder of main
TEST_BODY = "import unittest\n\n\nclass MathTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n"
FOUND_NOTE = "found by moshpit in the project's test files, nothing runs until you accept it"
FOUND_COMMAND = "python3 -m unittest"
SYNC_URL = f"/v1/projects/{DEMO_ID}/sync"  # the route the "Sync the project" button posts to


@pytest.fixture
def home(browser, tmp_path):  # noqa: F811
    """A served demo project with its own repo folder, and the way to open its home at a width. Every page is
    closed after the test."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    repo = tmp_path / "repo"
    seed_demo(path, repo)
    pages = []
    with serve(create_app(path, ui_dist=DIST)) as base:

        def go(width=1280):
            page = browser.new_page(viewport={"width": width, "height": 844 if width < 500 else 800})
            pages.append(page)
            page.goto(f"{base}/#{HOME}")
            return page

        try:
            yield SimpleNamespace(base=base, path=path, repo=repo, go=go)
        finally:
            for page in pages:  # the pages close before the server stops: open connections keep it serving
                close_page(page)


def sync(world, page):
    """Ask the server to sync through a same-origin fetch: the route tells the open page which commands wait, so
    the page learns about them without being reloaded."""
    status = page.evaluate(f"() => fetch('{SYNC_URL}', {{ method: 'POST' }}).then((r) => r.status)")
    assert status == 200, f"the sync route answered {status}"


def commit_tests(world):
    """Commit the test file the search reads. `commit_in` writes the file but does not make its folder."""
    folder = Path(world.repo) / TEST_FILE
    folder.parent.mkdir(parents=True, exist_ok=True)
    commit_in(world.repo, {TEST_FILE: TEST_BODY}, "test files")


def found(world, width=1280):
    """A page whose store is empty and whose repo has a test file: after the sync the found command waits under
    "Commands to review"."""
    change(world.path)
    commit_tests(world)
    page = world.go(width)
    sync(world, page)
    card = page.get_by_role("region", name="Commands to review")
    offer = card.get_by_role("group", name="Proposed command test")
    offer.wait_for()
    return page, card, offer


def shot(page, name):
    if SHOTS:
        folder = Path(SHOTS)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / name), full_page=True)


def test_a_sync_offers_the_command_it_found_under_commands_to_review(home):
    change(home.path)
    commit_tests(home)
    page = home.go(1280)
    card = page.get_by_role("region", name="Commands to review")
    card.get_by_role("group", name="Type a test command").wait_for()  # nothing found yet: the field stands alone
    sync(home, page)
    offer = card.get_by_role("group", name="Proposed command test")
    offer.wait_for()  # the offer comes by itself: the page was never reloaded
    assert card.get_by_role("group", name="Type a test command").count() == 0  # the offer takes the field's place
    assert FOUND_NOTE in offer.inner_text()  # the words say moshpit found it and nothing runs until the yes
    assert offer.locator(".cmd-line").inner_text() == FOUND_COMMAND
    assert offer.get_by_role("textbox").count() == 1  # a word can be typed in its place, as for the architect's
    assert "project.yaml" not in offer.inner_text()  # storing the found command writes no file, so it does not claim one
    assert stored(home.path, "test") is None  # nothing is stored before the yes
    shot(page, "first-try-found-1280.png")


def test_adopting_the_found_command_stores_it_and_writes_no_project_file(home):
    page, card, offer = found(home)
    head = run_git(home.repo, "rev-parse", "HEAD")
    offer.get_by_role("button", name="Adopt").click()
    card.get_by_text("Saved test command.").wait_for()
    assert stored(home.path, "test") == ["python3", "-m", "unittest"]
    offer.wait_for(state="detached")  # goes with the reload
    assert run_git(home.repo, "rev-parse", "HEAD") == head  # the store only: no file, no commit by moshpit
    assert run_git(home.repo, "status", "--porcelain") == ""
    shot(page, "first-try-adopted-1280.png")


def test_a_typed_command_replaces_the_found_one(home):
    page, card, offer = found(home)
    offer.get_by_role("textbox").fill("")
    assert offer.get_by_role("button", name="Adopt").is_disabled()  # an emptied word is not a command
    offer.get_by_role("textbox").fill("python3 -m pytest tests")
    offer.get_by_role("button", name="Adopt").click()
    card.get_by_text("Saved test command.").wait_for()
    assert stored(home.path, "test") == ["python3", "-m", "pytest", "tests"]


@pytest.mark.parametrize("width", [390, 1280])
def test_with_nothing_found_the_field_stands_alone_and_adopts_what_is_typed(home, width):
    change(home.path)  # no test file is committed: the sync would find nothing
    page = home.go(width)
    card = page.get_by_role("region", name="Commands to review")
    group = card.get_by_role("group", name="Type a test command")
    group.wait_for()
    assert group.get_by_text("No test command is accepted yet").is_visible()
    assert group.get_by_text("nothing runs until you accept it").is_visible()
    button = group.get_by_role("button", name="Adopt test command")
    assert button.is_disabled()  # nothing to adopt before a word is typed
    shot(page, f"first-try-alone-{width}.png")  # the field standing in the card alone
    group.get_by_role("textbox").fill("python3 -m pytest tests")
    button.click()
    card.get_by_text("Saved test command.").wait_for()
    assert stored(home.path, "test") == ["python3", "-m", "pytest", "tests"]
    group.wait_for(state="detached")
    assert fits(page)


def test_a_typed_command_that_cannot_be_a_command_says_plain_words(home):
    change(home.path)
    page = home.go(1280)
    card = page.get_by_role("region", name="Commands to review")
    group = card.get_by_role("group", name="Type a test command")
    group.wait_for()
    group.get_by_role("textbox").fill("pytest {nope}")
    group.get_by_role("button", name="Adopt test command").click()
    card.get_by_role("alert").filter(has_text="unknown placeholder {nope}").wait_for()
    assert stored(home.path, "test") is None  # the refusal stores nothing
    assert group.get_by_role("textbox").input_value() == "pytest {nope}"  # the refusal keeps the word: another try starts from it
    group.wait_for()  # the field stays: another word can be typed


def test_after_a_sync_the_offer_appears_without_a_reload(home):
    change(home.path)
    commit_tests(home)
    page = home.go(390)
    card = page.get_by_role("region", name="Commands to review")
    card.get_by_role("group", name="Type a test command").wait_for()  # the page has its data
    page.evaluate("window.__opened = 'no reload'")
    assert card.get_by_role("group", name="Proposed command test").count() == 0
    sync(home, page)
    offer = card.get_by_role("group", name="Proposed command test")
    offer.wait_for()  # the offer arrives while the page stays: the sync told the open page
    assert page.evaluate("window.__opened") == "no reload"  # the window lived on: nothing reloaded it
    assert fits(page)
    shot(page, "first-try-synced-390.png")


def test_a_command_already_set_is_not_offered_again(home):
    change(home.path)
    accept(home.path, "test", "pytest")
    commit_tests(home)
    page = home.go(1280)
    sync(home, page)
    page.reload()
    page.get_by_role("heading", name="Dispatcher").wait_for()  # the reloaded page has its data
    page.get_by_role("heading", name="Accepted commands").wait_for()  # the commands have arrived: the accepted one is shown
    card = page.get_by_role("region", name="Commands to review")
    assert card.count() == 0  # the accepted command wins: a sync offers nothing next to it
    assert stored(home.path, "test") == ["pytest"]