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
B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
PNG = base64.b64decode(B64)
AT = "2026-03-14T14:22:00"
SECTION = "moshpit's pictures"
# a page with no break point in its path: without wrapping it overflows a phone
LONG = "/bookings/" + "a" * 60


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
        create_task(conn, DEMO_ID, "A task whose pictures and a reason stand together", actor_id="A-01")  # T-7
        create_task(conn, DEMO_ID, "A task with a long page address", actor_id="A-01")  # T-8
        create_task(conn, DEMO_ID, "A task whose asked page carries a query, a hash or a bad address", actor_id="A-01")  # T-9
        # UI tasks: their report carries the no-pictures line, which the pictures section then answers
        conn.execute("UPDATE task SET role_id = 'frontend-dev' WHERE project_id = ? AND id IN ('T-1', 'T-5')", (DEMO_ID,))
        conn.execute("UPDATE run SET task_id = 'T-1' WHERE project_id = ? AND id = 'R-91'", (DEMO_ID,))
        append_run_event(conn, None, DEMO_ID, "R-91", "system",  # the builder's report, so the order on T-1 can be read
                         {"event": "done", "summary": "Added a second code to the cart",
                          "evidence": {"scenarios": [{"title": "two codes", "command": "pytest -q", "result": "pass", "note": ""}]}})
        conn.execute("UPDATE run SET task_id = 'T-5' WHERE project_id = ? AND id = 'R-90'", (DEMO_ID,))
        append_run_event(conn, None, DEMO_ID, "R-90", "system",  # a report with no pictures record behind it
                         {"event": "done", "summary": "Added a second code to the cart",
                          "evidence": {"scenarios": [{"title": "two codes", "command": "pytest -q", "result": "pass", "note": ""}]}})
        conn.commit()
    finally:
        conn.close()
    app = create_app(tmp / "o.db", ui_dist=DIST)
    # records as the browser leaves them (flow/browser.py `_shown`): `page` as asked, `reached` the full address the page
    # ended on, with the query values masked and the query names kept
    shots = [Shot("/book", "http://localhost:4173/book?day=...", "desktop", PNG),
             Shot("/book", "http://localhost:4173/book?day=...", "phone", PNG),
             Shot("/my-bookings", "http://localhost:4173/sign-in?next=...", "desktop", PNG),
             Shot("/my-bookings", "http://localhost:4173/sign-in?next=...", "phone", PNG)]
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
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-7",  # pictures and a reason together, as _draw leaves them
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d", shots[:2],
                             reason=f"{LONG}: the page is not the app's: open a path of the app"), AT)
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-8",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d",
                             [Shot(LONG, f"http://localhost:4173{LONG}?filter=...", "desktop", PNG)]), AT)
    # a page asked with a query, a hash route or a non-ASCII letter, a page that ended elsewhere, and an address no browser could end on
    picture_store.save(app.state.runs.data_dir, DEMO_ID, "T-9",
                       Taken("4be1c079d2e5f0a1b2c3d4e5f60718293a4b5c6d",
                             [Shot("/book?day=1", "http://localhost:4173/book?day=...", "desktop", PNG),
                              Shot("/#/book", "http://localhost:4173#...", "desktop", PNG),
                              Shot("/my", "http://localhost:4173/sign-in?next=...", "desktop", PNG),
                              Shot("/café", "http://localhost:4173/caf%C3%A9", "desktop", PNG),
                              Shot("/broken", "http://localhost:99999/x", "desktop", PNG)]), AT)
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


def test_the_ended_line_shows_the_path_and_marks_only_a_page_that_ended_elsewhere(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-1", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("Taken by moshpit from commit 4be1c07").wait_for()
        plain = sec.get_by_text("ended on /book", exact=True)
        assert plain.count() == 1
        assert plain.get_attribute("class") == "detail", "the page ended where it was asked: no mark"
        marked = sec.get_by_text("ended on /sign-in", exact=True)
        assert marked.count() == 1
        assert marked.get_attribute("class") == "verdict open", "a page that ended elsewhere is marked"
        assert sec.get_by_text("4173").count() == 0, "the address itself is not shown, only its path"
        assert sec.get_by_text("Not every page").count() == 0, "no reason, no line"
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
        said = sec.get_by_text("The pictures below use the packages from before the change.")  # the drawing's sentence
        said.wait_for()
        m, s = mark.bounding_box(), said.bounding_box()
        assert m["y"] + m["height"] <= s["y"] + 1, "the sentence stands under the mark"
        assert s["y"] + s["height"] <= sec.locator("figure").first.bounding_box()["y"] + 1, "and above the pictures"
    finally:
        close_page(page)


def test_a_reason_with_some_pictures_says_not_every_page(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-7", PHONE)
    try:
        sec = page.get_by_role("region", name=SECTION)
        line = sec.get_by_text("Not every page: ")
        line.wait_for()
        assert line.bounding_box()["y"] < sec.locator("figure").first.bounding_box()["y"], "above the pictures"
        assert sec.locator("figure").count() == 2, "the pictures that were taken still show"
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, "the long path in the reason wraps"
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


def test_the_report_drops_the_no_pictures_line_when_the_section_shows_them(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-1", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("Taken by moshpit").wait_for()
        page.get_by_role("region", name="What the builder ran").wait_for()
        assert page.get_by_text("No pictures yet.").count() == 0
    finally:
        close_page(page)


def test_no_pictures_yet_stands_when_there_is_no_record(site, browser):  # noqa: F811
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-5")
        page.get_by_role("region", name="What the builder ran").wait_for()
        assert page.get_by_text("No pictures yet.").count() == 1, "with no section to show pictures, the line stays"
        assert page.get_by_role("region", name=SECTION).count() == 0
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


def test_a_long_address_wraps_on_a_phone(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-8", PHONE)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text(LONG, exact=True).wait_for()  # the page, as asked
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, "the long path wraps, it does not overflow"
    finally:
        close_page(page)


def test_the_tests_block_starts_folded_and_opens_on_click(site, browser):  # noqa: F811
    shot = f"data:image/png;base64,{B64}"  # a real png: an open fold must give the picture a box
    scenario = {"id": "S1", "title": "Add", "given": "a", "when": "b", "then": "c", "covers": [], "status": "pass",
                "run": "r", "ran_at": None, "message": None, "task_id": None,
                "evidence": {"screenshot": [shot], "video": [], "trace": []}, "by_viewport": {}}
    view = {"warning": None, "item_id": "I-7", "status": "approved", "path": None, "uncovered": [], "no_criteria": False,
            "note": None, "approval_id": None, "test_task_id": "T-1", "test_task_status": "done",
            "scenarios": [scenario], "totals": {"pass": 1, "fail": 0, "not_run": 0}}
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.route("**/acceptance/items/I-7", lambda route: route.fulfill(json=view))
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes/I-7")
        details = page.locator("article.scenario details.scn")
        details.wait_for()
        assert not details.evaluate("(el) => el.open"), "the tests block starts folded"
        img = details.locator("img.shot")
        assert not img.is_visible(), "the picture is hidden while the block is folded"
        assert details.locator("summary").evaluate("(el) => getComputedStyle(el, '::after').content") == '"+"'
        details.locator("summary").click()
        img.wait_for(state="visible")
        assert details.evaluate("(el) => el.open")
        assert details.locator("summary").evaluate("(el) => getComputedStyle(el, '::after').content") == '"−"'
    finally:
        close_page(page)


def test_a_page_asked_with_a_query_or_a_hash_is_not_marked_as_ended_elsewhere(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-9", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("Taken by moshpit from commit 4be1c07").wait_for()
        plain = sec.get_by_text("ended on /book", exact=True)
        assert plain.count() == 1 and plain.get_attribute("class") == "detail", "the query holds what was typed in"
        hashed = sec.get_by_text("ended on /#...", exact=True)
        assert hashed.count() == 1 and hashed.get_attribute("class") == "detail", "the hash route is the page itself and its hash shows"
        said = sec.get_by_text("ended on /caf%C3%A9", exact=True)
        assert said.count() == 1 and said.get_attribute("class") == "detail", "the non-ASCII letter encodes the same on both sides"
        marked = sec.get_by_text("ended on /sign-in", exact=True)
        assert marked.count() == 1 and marked.get_attribute("class") == "verdict open", "a page that ended elsewhere"
    finally:
        close_page(page)


def test_an_address_no_browser_could_end_on_shows_as_text(site, browser):  # noqa: F811
    page = open_task(site, browser, "T-9", DESKTOP)
    try:
        sec = page.get_by_role("region", name=SECTION)
        sec.get_by_text("Taken by moshpit from commit 4be1c07").wait_for()
        said = sec.get_by_text("ended on http://localhost:99999/x", exact=True)
        assert said.count() == 1, "the address itself, as text: no address parses it"
        assert said.get_attribute("class") == "verdict open"
    finally:
        close_page(page)