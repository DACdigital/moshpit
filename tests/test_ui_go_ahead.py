"""The tick on a kept milestone's card that lets the lead of an autonomous project start it.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from tests.test_task_order_move import planned  # noqa: E402,F401  (fixture)
from tests.test_ui_future import card, change, keep, page, site  # noqa: E402,F401
from tests.test_ui_next_actor import browser  # noqa: E402,F401  (the browser fixture)
from tests.waiting import until  # noqa: E402


def held(f):
    return [m["id"] for m in f.c.get("/v1/projects/demo/roadmap/view").json()["phases"] if m["go_ahead"]]


def test_a_person_gives_the_go_ahead_on_the_card(site, page):
    f, url = site
    first, second = keep(f, "German customers"), keep(f, "Monthly numbers")
    change(f, "UPDATE project SET autonomy = 'autonomous'")
    page.goto(url)
    one = card(page, f"{first} German customers").get_by_role("checkbox")
    later = card(page, f"{second} Monthly numbers")
    later.get_by_text(f"The lead may start this when {first} is done", exact=True).wait_for()
    assert not one.is_checked()
    # words of two lines must not squeeze the box
    page.set_viewport_size({"width": 1280, "height": 900})
    assert later.get_by_role("checkbox").bounding_box()["width"] == one.bounding_box()["width"] == 18
    one.click()
    until(lambda: held(f) == [first], "go-ahead kept")
    page.reload()
    assert card(page, f"{first} German customers").get_by_role("checkbox").is_checked()
    if shots := os.environ.get("SHOTS"):
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            page.reload()
            card(page, f"{first} German customers").scroll_into_view_if_needed()
            page.screenshot(path=f"{shots}/go-ahead-{width}.png")
    card(page, f"{first} German customers").get_by_role("checkbox").click()
    until(lambda: held(f) == [], "go-ahead taken back")


def test_a_supervised_project_has_no_tick(site, page):
    f, url = site
    mid = keep(f, "German customers")
    page.goto(url)
    kept = card(page, f"{mid} German customers")
    kept.wait_for()
    assert kept.get_by_role("checkbox").count() == 0
