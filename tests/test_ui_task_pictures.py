"""moshpit's own pictures on the task's outcome page: the record of the latest result, its states and its layout.
Skipped without playwright, a browser or ui/dist."""

import base64

import pytest

from moshpit import db
from moshpit.events import append_run_event
from moshpit.flow import picture_store
from moshpit.flow.pictures import Shot, Taken
from tests.task_helpers import create_task
from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

DESKTOP = {"width": 1280, "height": 900}
# a real 1x1 png: the page must lay the pictures out, a broken image would give it no box
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
AT = "2026-03-14T14:22:00"
SECTION = "moshpit's pictures"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("task-pictures")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        create_task(conn, DEMO_ID, "A task with no pictures of its own", actor_id="A-01")  # T-5
        create_task(conn, DEMO_ID, "A task with a page that has one shot", actor_id="A-01")  # T-6
        conn.execute("UPDATE run SET task_id = 'T-1' WHERE project_id = ? AND id = 'R-91'", (DEMO_ID,))
        append_run_event(conn, None, DEMO_ID, "R-91", "system",  # the builder's report, so the order on T-1 can be read
                         {"event": "done", "summary": "Added a second code to the cart",
                          "evidence": {"scenarios": [{"title": "two codes", "command": "pytest -q", "result": "pass", "note": ""}]}})
        conn.commit()
    finally:
        conn.close()
    app = create_app(tmp / "o.db", ui_dist=DIST)
    shots = [Shot("/book", "/book", "desktop", PNG), Shot("/book", "/book", "phone", PNG),
             Shot("/my-bookings", "/sign-in", "desktop", PNG), Shot("/my-bookings", "/sign-in", "phone", PNG)]
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-1", Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d", shots), AT)
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-2",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d", reason="the setup command failed"), AT)
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-3",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d", shots[:2], old_packages=True), AT)
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-4",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d",
                             [Shot("<b>bold</b>", "<script>bad()</script>", "desktop", PNG),
                              Shot("<b>bold</b>", "<script>bad()</script>", "phone", PNG)]), AT)
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-6",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d", shots[:1]), AT)  # a page with only a desktop shot
    with serve(app) as base:
        yield base


def open_task(site, browser, tid, viewport):  # noqa: F811
    page = browser.new_page(viewport=viewport)
    page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task={tid}")
    page.get_by_role("region", name=SECTION).wait_for()
    return page


def test_the_pictures_sit_beside_desktop_and_phone_on_a_wide_screen(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-1", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("Taken by moshpit from commit 4be1c07").wait_for()
        first = sec.locator("figure.desktop").first
        second = sec.locator("figure.desktop").nth(1)
        phone = sec.locator("figure.phone").first
        a, b, c = first.bounding_box(), second.bounding_box(), phone.bounding_box()
        assert a["y"] < b["y"], "one block per page, in order"
        assert c["x"] > a["x"] + a["width"] - 1, "desktop beside phone on a wide screen"
        assert sec.get_by_text("ended on /sign-in").count() == 1
        assert sec.locator("time").first.inner_text().endswith("14:22")
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        close_page(page)


def test_on_a_phone_the_phone_picture_comes_first(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-1", PHONE)
    try:
        sec = page.get_by_role("region", name=SECTION)
        phone = sec.locator("figure.phone").first
        desk = sec.locator("figure.desktop").first
        p, d = phone.bounding_box(), desk.bounding_box()
        assert p["y"] + p["height"] <= d["y"] + 1, "the phone picture stands above the desktop one"
        assert p["width"] <= 190, "the phone picture stays small on a phone"
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        close_page(page)


def test_a_reason_without_pictures_names_it(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-2", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("No pictures: the setup command failed").wait_for()
        assert sec.locator("figure").count() == 0
    finally:
        close_page(page)


def test_old_packages_is_marked_above_the_pictures(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-3", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        mark = sec.get_by_text("Packages are from main")
        mark.wait_for()
        assert mark.bounding_box()["y"] < sec.locator("figure").first.bounding_box()["y"]
        assert sec.locator("figure").count() == 2
    finally:
        close_page(page)


def test_a_task_without_a_record_has_no_section(site, browser):  # noqa: F811
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-5")
        page.get_by_text("No scenarios yet.").wait_for()  # the outcome page has loaded, with no pictures of its own
        assert page.get_by_role("region", name=SECTION).count() == 0
        assert page.get_by_text("No pictures:").count() == 0
    finally:
        close_page(page)


def test_a_page_address_or_reason_with_html_characters_shows_as_text(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-4", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        addr = sec.locator("b.mono").first
        addr.get_by_text("<b>bold</b>", exact=True).wait_for()
        assert addr.inner_text() == "<b>bold</b>" and addr.locator("b").count() == 0
        assert sec.get_by_text("ended on <script>bad()</script>").count() == 1
        assert sec.locator("script").count() == 0
    finally:
        close_page(page)


def test_the_pictures_stand_above_the_builder_report(site, browser):
    page = open_task(site, browser, "T-1", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        report = page.get_by_role("region", name="What the builder ran")
        sec.get_by_text("Taken by moshpit").wait_for()
        report.wait_for()
        s, b = sec.bounding_box(), report.bounding_box()
        assert s["y"] + s["height"] <= b["y"] + 1, "the pictures come before What the builder ran"
    finally:
        close_page(page)


def test_a_page_with_only_one_shot_shows_only_that_shot(site, browser):
    page = open_task(site, browser, "T-6", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        assert sec.locator("figure").count() == 1, "the missing size draws no empty figure"
        assert sec.locator("figure.desktop").count() == 1 and sec.locator("figure.phone").count() == 0
    finally:
        close_page(page)