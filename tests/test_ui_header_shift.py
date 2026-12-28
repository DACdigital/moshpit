"""The order page's first row does not move when the project's answer arrives late: the header keeps the room of
the chips it has not shown yet, so a drag aims at the row it was aimed at. Desktop is the scope: a drag is a mouse
gesture, and there the late chips wrap to exactly the one row the header reserves.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from tests.test_task_order_move import planned  # noqa: E402,F401  (planned is a fixture)
from tests.test_ui_next_actor import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_routes import close_page  # noqa: E402
from tests.ui_server import serve  # noqa: E402


@pytest.fixture
def site(planned):  # noqa: F811
    """(url): the order page of the planned project, served over its own database."""
    from moshpit.api import create_app

    with planned.c.app.state.flow.conn() as c:
        path = c.execute("PRAGMA database_list").fetchone()["file"]
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield f"{base}/#/p/demo/roadmap/order"


@pytest.fixture
def page(browser):  # noqa: F811
    p = browser.new_page()
    yield p
    close_page(p)


def rows(page):
    return page.locator("ol.order > li")


def settled(page):
    """Waits until the header's height stops changing: the layout has settled for this visit."""
    page.wait_for_function("""() => {
      const h = document.querySelector('header.top')?.offsetHeight ?? 0
      const stable = window.__topH === h
      window.__topH = h
      return stable
    }""")


def test_the_first_row_does_not_move_when_the_project_arrives(site, page):
    url = site
    page.set_viewport_size({"width": 1280, "height": 800})
    held = []
    page.route("**/v1/projects/demo", lambda route: held.append(route))  # the project's detail: the chips come with it
    try:
        page.goto(url)
        # The page is shown after its wait even without the project's answer: the rows stand there, the header
        # without its chips. That is the moment a drag can be aimed.
        rows(page).first.wait_for(state="visible")
        page.wait_for_function("document.fonts.status === 'loaded'")
        settled(page)
        first = rows(page).first
        before, header_before = first.bounding_box(), page.locator("header.top").bounding_box()
        for route in held:  # the answer arrives late
            route.continue_()
        page.locator('header.top [aria-label="Project seats"]').wait_for()  # the chips are in the header
        settled(page)
        after, header_after = first.bounding_box(), page.locator("header.top").bounding_box()
        assert after["y"] == before["y"], (
            f"the first row moved {before['y']} -> {after['y']} px when the project arrived "
            f"(header {header_before['height']} -> {header_after['height']} px)"
        )
    finally:
        page.unroute("**/v1/projects/demo")