"""The order page's first row does not move when the project's answer arrives late, nor when the load fails: the
header keeps the chips' row at a fixed height before the answer, after it and after a failure, so a drag aims at
the row it was aimed at. Desktop is the scope of the height: a drag is a mouse gesture, and there the late chips
wrap to exactly the one row the header reserves. Widths 1280, 1920 and 2560, the 1920 probe with a project owner
set, and a slow failed load are covered below. One phone test: the row dissolves there and the chips keep the bar's
own order below the title, so the row moves nothing on a phone either.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from tests.test_task_order_move import planned  # noqa: E402,F401  (planned is a fixture)
from tests.test_ui_next_actor import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_routes import close_page, pump  # noqa: E402
from tests.ui_server import serve  # noqa: E402
from tests.waiting import until  # noqa: E402


@pytest.fixture
def site(planned):  # noqa: F811
    """(url): the order page of the planned project, served over its own database."""
    from moshpit.api import create_app

    with planned.c.app.state.flow.conn() as c:
        path = c.execute("PRAGMA database_list").fetchone()["file"]
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield f"{base}/#/p/demo/roadmap/order"


@pytest.fixture
def owner_set(planned):  # noqa: F811
    """The project with an owner set: seats.label in integrations.yaml beside the database, which the server reads
    at use time. The "Project owner not set" chip then stands down: the reviewer's wide-screen probe chip set."""
    with planned.c.app.state.flow.conn() as c:
        path = Path(c.execute("PRAGMA database_list").fetchone()["file"])
    (path.parent / "integrations.yaml").write_text(
        json.dumps({"demo": {"seats": {"label": {"kind": "human", "name": "Sam Example"}}}}))
    yield


@pytest.fixture
def page(browser):  # noqa: F811
    p = browser.new_page()
    yield p
    close_page(p)


def rows(page):
    return page.locator("ol.order > li")


def bar(page):
    return page.locator("header.top")


def settled(page):
    """Waits until the header's height stops changing: the layout has settled for this visit."""
    page.wait_for_function("""() => {
      const h = document.querySelector('header.top')?.offsetHeight ?? 0
      const stable = window.__topH === h
      window.__topH = h
      return stable
    }""")


def hold_detail(page):
    """Holds the project's detail request: the chips come with it."""
    held = []
    page.route("**/v1/projects/demo", lambda route: held.append(route))
    return held


def nothing_moves(site, page, width):
    """The shared body: the page stands with the detail held, the answer arrives late, and neither the header's
    height nor the first row moves between the two moments."""
    page.set_viewport_size({"width": width, "height": 800})
    held = hold_detail(page)
    try:
        page.goto(site)
        # The page is shown after its wait even without the project's answer: the rows stand there, the header
        # without its chips. That is the moment a drag can be aimed.
        rows(page).first.wait_for(state="visible")
        page.wait_for_function("document.fonts.status === 'loaded'")
        settled(page)
        first = rows(page).first
        before, head_before = first.bounding_box(), bar(page).bounding_box()
        for route in held:  # the answer arrives late
            route.continue_()
        page.locator('header.top [aria-label="Project seats"]').wait_for()  # the chips are in the header
        settled(page)
        after, head_after = first.bounding_box(), bar(page).bounding_box()
        assert head_after["height"] == head_before["height"], (
            f"the header changed height {head_before['height']} -> {head_after['height']} px at {width} px "
            f"when the project arrived")
        assert after["y"] == before["y"], (
            f"the first row moved {before['y']} -> {after['y']} px when the project arrived at {width} px "
            f"(header {head_before['height']} -> {head_after['height']} px)")
    finally:
        page.unroute("**/v1/projects/demo")


@pytest.mark.parametrize("width", [1280, 1920, 2560], ids=["1280", "1920", "2560"])
def test_the_first_row_does_not_move_when_the_project_arrives(site, page, width):
    nothing_moves(site, page, width)


def test_the_chip_row_stands_only_on_project_pages(site, page):
    """A page without a project keeps the bar it had: the chip row exists to hold the room of a project's chips,
    and an empty one on /new would grow that header by the row's height for nothing."""
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(site.split("#")[0] + "/#/new")
    page.wait_for_function("document.querySelector('header.top .ttl')?.textContent === 'New project'")
    assert page.locator("header.top .chiprow").count() == 0, (
        "an empty chip row stands on the new-project page, which has no project's chips to reserve room for")
    page.goto(site)
    rows(page).first.wait_for(state="visible")
    assert page.locator("header.top .chiprow").count() == 1, (
        "the project page has no chip row, so the late chips have no room reserved")


def test_the_header_height_holds_at_1920_with_an_owner_set(site, page, owner_set):
    nothing_moves(site, page, 1920)
    # The configured owner took the place of the "Project owner not set" chip: the probe runs on that chip set.
    assert page.locator("header.top .chip").filter(has_text="Project owner not set").count() == 0


def test_the_phone_keeps_the_chips_in_their_row_below_the_title(site, page):
    """On a phone the chip row dissolves (display: contents) and the chips are the bar's own items: they keep the
    phone's order — below the title and the stop button's row, as before the row existed — and do not jump above
    the title into the menu button's row."""
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(site)
    page.locator('header.top [aria-label="Project seats"]').wait_for()
    settled(page)
    chip = page.locator('header.top [aria-label="Project seats"]').bounding_box()
    ttl = page.locator("header.top .ttl").bounding_box()
    assert chip["y"] > ttl["y"], (
        f"on a phone the project's chips stand at y={chip['y']} px, above the title at y={ttl['y']} px: the phone's "
        f"chip rules do not reach the chips inside the row, so they lose the bar's order")


@pytest.mark.parametrize("width", [1280, 1920, 2560], ids=["1280", "1920", "2560"])
def test_the_header_does_not_shrink_when_the_load_fails_slowly(site, page, width):
    page.set_viewport_size({"width": width, "height": 800})
    held = hold_detail(page)
    try:
        page.goto(site)
        # The page stands after its wait, the detail still held: the same moment a drag can be aimed.
        rows(page).first.wait_for(state="visible")
        page.wait_for_function("document.fonts.status === 'loaded'")
        settled(page)
        head_before = bar(page).bounding_box()
        for route in held:  # the answer fails slowly, after the page was shown
            route.fulfill(status=500, content_type="application/json", body='{"detail": "boom"}')
        # This page shows nothing of a failed detail load (the order view reads no detail error), so the proof that
        # the failure was handled without moving anything is a bounded window in which the height does not change.
        with pytest.raises(AssertionError):
            until(lambda: bar(page).bounding_box()["height"] != head_before["height"],
                  "the header shrank after the failed load", wait_s=5,
                  observe=lambda: bar(page).bounding_box()["height"], pump=pump(page))
    finally:
        page.unroute("**/v1/projects/demo")