"""The project page: the approved tasks that are not merged on GitHub yet, and why.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import os

import pytest

from moshpit.flow import github_wait
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

BLOCK = 'section[aria-label="Waiting to merge"]'
WAITS = [
    {"id": "T-12", "title": "Export the report as CSV",
     "text": github_wait.text({"outcome": "wait", "why": "running", "names": ["tests (3.12)", "lint"], "told": True})},
    {"id": "T-14", "title": "Keep the filter after a reload",
     "text": github_wait.text({"outcome": "stop", "why": "failed", "names": ["build"], "told": False})},
]


@pytest.mark.parametrize("width", [390, 1280])
def test_the_page_says_what_waits_to_be_merged_and_why(browser, app_url, width):  # noqa: F811
    page = browser.new_page(viewport={"width": width, "height": 900})

    def answer(route):
        r = route.fetch()
        route.fulfill(response=r, body=json.dumps(r.json() | {"merge_waits": WAITS}))
    page.route("**/next", answer)
    try:
        page.goto(f"{app_url[0]}/#/p/{DEMO_ID}")
        block = page.locator(BLOCK)
        for entry in WAITS:
            block.get_by_text(entry["title"]).wait_for()
            block.get_by_text(entry["text"]).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if shots := os.environ.get("MERGE_WAITS_SHOTS"):
            page.set_viewport_size({"width": width, "height": 2600})  # so that no fixed bar lies over the card
            block.screenshot(path=f"{shots}/waiting-{width}.png")
    finally:
        close_page(page)
