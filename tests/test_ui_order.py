"""The order page: one order for all open tasks; a person moves a task and cannot put it above one it waits for.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from moshpit import db  # noqa: E402
from moshpit.flow import order_move  # noqa: E402
from tests.test_task_order_move import planned, tid, titles  # noqa: E402,F401  (planned is a fixture)
from tests.test_ui_next_actor import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_routes import close_page  # noqa: E402
from tests.ui_server import serve  # noqa: E402


@pytest.fixture
def site(planned):  # noqa: F811
    """(flow, db path, open(width) -> the order page)."""
    from moshpit.api import create_app

    with planned.c.app.state.flow.conn() as c:
        path = c.execute("PRAGMA database_list").fetchone()["file"]
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield planned, path, f"{base}/#/p/demo/roadmap/order"


@pytest.fixture
def page(browser):  # noqa: F811
    p = browser.new_page()
    yield p
    close_page(p)


def rows(page):
    return page.locator("ol.order > li")


def shows(page, *names):
    """Waits until the rows stand in this order."""
    page.wait_for_function("(want) => JSON.stringify([...document.querySelectorAll('ol.order .o-title')]"
                           ".map((e) => e.textContent)) === JSON.stringify(want)", arg=list(names))


def click(page, name):
    page.get_by_role("button", name=name, exact=True).click()


def test_the_rows_say_why_a_task_cannot_start(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    add = rows(page).nth(1)
    add.get_by_text(f"waits for {tid(f, 'runbook')}").wait_for()
    add.get_by_text("waiting", exact=True).wait_for()


def test_an_arrow_moves_a_task_and_the_order_stays_after_a_reload(site, page):
    f, _, url = site
    page.goto(url)
    click(page, f"Move {tid(f, 'page')} up")
    shows(page, "runbook", "add", "page", "hint", "index")
    page.get_by_role("status").get_by_text(f"{tid(f, 'page')} is now at place 3.").wait_for()
    page.reload()
    shows(page, "runbook", "add", "page", "hint", "index")
    assert titles(f) == ["runbook", "add", "page", "hint", "index"]


def test_a_move_above_what_it_waits_for_asks_to_move_both(site, page):
    f, _, url = site
    page.goto(url)
    click(page, f"Move {tid(f, 'add')} up")
    ask = page.get_by_role("alertdialog", name="Move both")
    ask.get_by_text(f"{tid(f, 'add')} cannot stand above {tid(f, 'runbook')}, which it waits for.").wait_for()
    click(page, "Cancel")
    ask.wait_for(state="detached")
    assert titles(f) == ["runbook", "add", "hint", "page", "index"]

    click(page, f"Place 2 of {tid(f, 'add')}: move to another place")
    page.get_by_role("spinbutton").fill("5")
    click(page, "Move")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.get_by_text("Move both down, to places 4 and 5?").wait_for()
    assert page.get_by_role("spinbutton").bounding_box()["width"] <= 100
    ask.get_by_label("Why (optional)").fill("later is fine")
    click(page, "Move both")
    shows(page, "runbook", "page", "index", "add", "hint")
    assert "later is fine" in f.sql("SELECT detail FROM audit_event WHERE action = 'moved task'")[0]["detail"]


def test_move_to_a_place_by_tapping_its_number(site, page):
    f, _, url = site
    page.goto(url)
    click(page, f"Place 4 of {tid(f, 'page')}: move to another place")
    page.get_by_role("spinbutton").fill("1")
    click(page, "Move")
    shows(page, "page", "runbook", "add", "hint", "index")


def test_a_move_after_somebody_elses_move_is_not_made(site, page):
    f, path, url = site
    held, old, reads = [], [], ["old"]

    # The page reads again soon after it opens and drops the first answer if that is still on its way. So every read
    # until the press gets the list as it was (a late one must not show the move). Reads from the press on are held,
    # and reads after the release go to the server.
    def read(route):
        if reads[0] == "held":
            held.append(route)
            return
        if reads[0] == "real":
            route.continue_()
            return
        if not old:
            old.append(route.fetch().json())
        route.fulfill(json=old[0])

    page.route("**/roadmap/order", read)
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    conn = db.connect(path)  # not through the server: the page hears nothing of it
    order_move.move(conn, "demo", tid(f, "page"), tid(f, "runbook"), version=0, both=False, reason="", actor_id="ola")
    conn.close()
    reads[0] = "held"
    click(page, f"Move {tid(f, 'page')} up")
    note = page.get_by_role("status")
    note.get_by_text("Somebody else moved a task.").wait_for()
    note.get_by_text(f"ola moved {tid(f, 'page')} to place 1 while this page was open.").wait_for()
    reads[0] = "real"
    for route in held:
        route.continue_()
    shows(page, "page", "runbook", "add", "hint", "index")


def test_no_open_tasks_says_so(site, page):
    f, path, url = site
    conn = db.connect(path)
    conn.execute("UPDATE task SET status = 'done'")
    conn.commit()
    conn.close()
    page.goto(url)
    page.get_by_text("No open tasks").wait_for()


def test_the_page_fits_a_phone_and_the_two_views_are_linked(site, page):
    _, _, url = site
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
    for button in page.locator("ol.order button").all():
        box = button.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 34, box
    page.get_by_role("link", name="Timeline").click()
    page.get_by_role("heading", name="Proof").wait_for()
    page.get_by_role("link", name="Order", exact=True).click()
    shows(page, "runbook", "add", "hint", "page", "index")


def test_the_buttons_stay_off_until_the_moved_list_is_there(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    held = []
    page.route("**/roadmap/order", lambda route: held.append(route))  # the page's reads, not its moves
    up = page.get_by_role("button", name=f"Move {tid(f, 'page')} up", exact=True)
    up.click()
    page.get_by_role("status").get_by_text("is now at place 3.").wait_for()
    assert up.is_disabled()  # the rows still show the old order: a second press would name the old version
    for route in held:  # a read that arrives meanwhile is appended and released too
        route.continue_()
    page.unroute("**/roadmap/order")
    up.click()
    shows(page, "runbook", "page", "add", "hint", "index")
    assert not page.get_by_text("Somebody else moved a task.").count()


def test_move_both_names_who_waits_when_the_order_already_contradicts_a_wait(site, page):
    f, path, url = site
    conn = db.connect(path)
    for place, title in enumerate(("add", "page", "runbook", "hint", "index"), 1):
        conn.execute("UPDATE task SET place = ? WHERE title = ?", (place, title))
    conn.commit()
    conn.close()
    page.goto(url)
    click(page, f"Place 1 of {tid(f, 'add')}: move to another place")
    page.get_by_role("spinbutton").fill("2")
    click(page, "Move")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.get_by_text(f"{tid(f, 'add')} cannot stand above {tid(f, 'runbook')}, which it waits for.").wait_for()
    ask.get_by_text(f"{tid(f, 'runbook')} goes first.").wait_for()
    assert not ask.get_by_text("cannot stand below").count()


def test_a_task_can_be_dragged_onto_another(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")  # true of a page that is still held back, too
    # A drag aims at a row and then presses, so the rows must not move in between. A page that waited too long for the
    # project's answer is shown without it, and the top bar grows when it comes: wait for it, and for the other two
    # things that can still move the rows.
    page.locator('header.top [aria-label="Project seats"]').wait_for()
    page.locator(".side .ver").wait_for(state="attached")  # the overview's answer
    page.wait_for_function("document.fonts.status === 'loaded'")
    rows(page).nth(3).drag_to(rows(page).nth(1))
    shows(page, "runbook", "page", "add", "hint", "index")


@pytest.mark.parametrize("leave", ["Cancel", "Escape"])
def test_the_focus_goes_back_to_the_button_that_asked(site, page, leave):
    f, _, url = site
    page.goto(url)
    for opener in (f"Move {tid(f, 'add')} up", f"Place 2 of {tid(f, 'add')}: move to another place"):
        click(page, opener)
        if opener.startswith("Move"):
            page.get_by_role("alertdialog", name="Move both").wait_for()
        else:
            page.get_by_role("dialog", name="Move to place").wait_for()
        click(page, "Cancel") if leave == "Cancel" else page.keyboard.press("Escape")
        page.wait_for_function("(name) => document.activeElement?.getAttribute('aria-label') === name", arg=opener)


def test_a_place_out_of_range_means_the_nearest_end_and_the_same_place_moves_nothing(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    assert page.get_by_role("button", name=f"Move {tid(f, 'runbook')} up", exact=True).is_disabled()
    assert page.get_by_role("button", name=f"Move {tid(f, 'index')} down", exact=True).is_disabled()
    click(page, f"Place 4 of {tid(f, 'page')}: move to another place")
    page.get_by_role("spinbutton").fill("4")
    click(page, "Move")
    page.get_by_role("dialog").wait_for(state="detached")
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'moved task'")
    click(page, f"Place 3 of {tid(f, 'hint')}: move to another place")
    page.get_by_role("spinbutton").fill("99")
    page.locator("form.o-ask").evaluate("(form) => { form.noValidate = true }")  # as a browser without the check
    click(page, "Move")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.wait_for(state="detached")
    shows(page, "runbook", "add", "page", "index", "hint")


def test_a_read_that_fails_after_a_move_is_said(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    page.route("**/roadmap/order", lambda route: route.abort())  # the page's reads, not its moves
    click(page, f"Move {tid(f, 'page')} up")
    page.get_by_role("alert").get_by_text("The list could not be loaded again.").wait_for()


def test_a_place_move_refused_because_somebody_moved_keeps_the_typed_why(site, page):
    f, path, url = site
    held, old, reads = [], [], ["old"]

    # The hold of test_a_move_after_somebody_elses_move_is_not_made: the page sees the list as it was until the press,
    # then its reads are held, and go to the server after the release.
    def read(route):
        if reads[0] == "held":
            held.append(route)
            return
        if reads[0] == "real":
            route.continue_()
            return
        if not old:
            old.append(route.fetch().json())
        route.fulfill(json=old[0])

    page.route("**/roadmap/order", read)
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    conn = db.connect(path)  # not through the server: the page hears nothing of it
    order_move.move(conn, "demo", tid(f, "page"), tid(f, "runbook"), version=0, both=False, reason="", actor_id="ola")
    conn.close()
    reads[0] = "held"
    click(page, f"Place 4 of {tid(f, 'page')}: move to another place")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.wait_for()
    page.get_by_role("spinbutton").fill("2")
    ask.get_by_label("Why (optional)").fill("it is small now")
    click(page, "Move")
    note = page.get_by_role("status")
    note.get_by_text("Somebody else moved a task.").wait_for()
    note.get_by_text(f"ola moved {tid(f, 'page')} to place 1 while this page was open.").wait_for()
    # The refusal and the note are decided in the same render: the form is there or gone by now. The 5 s is only a
    # safety net; settling takes no time.
    ask.wait_for(state="attached", timeout=5000)
    reads[0] = "real"
    for route in held:
        route.continue_()
    shows(page, "page", "runbook", "add", "hint", "index")
    ask.wait_for(state="attached", timeout=5000)  # the reason outlives the reloaded list
    assert ask.get_by_label("Why (optional)").input_value() == "it is small now"


def test_a_place_move_refused_when_the_server_is_down_keeps_the_typed_why(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    click(page, f"Place 4 of {tid(f, 'page')}: move to another place")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.wait_for()
    page.get_by_role("spinbutton").fill("2")
    ask.get_by_label("Why (optional)").fill("the server was down")
    page.route("**/roadmap/order/move", lambda route: route.abort())  # the move is refused; the reads still work
    click(page, "Move")
    page.get_by_role("alert").get_by_text("The task was not moved.").wait_for()
    ask.wait_for(state="attached", timeout=5000)  # decided in the same render as the box; the 5 s is a safety net
    assert ask.get_by_label("Why (optional)").input_value() == "the server was down"
    page.unroute("**/roadmap/order/move")
    click(page, "Move")  # the same form and the same reason, now that the server answers
    shows(page, "runbook", "page", "add", "hint", "index")
    assert "the server was down" in f.sql("SELECT detail FROM audit_event WHERE action = 'moved task'")[0]["detail"]


def test_a_place_form_refused_again_keeps_the_typed_place_not_the_dependency_offer(site, page):
    f, _, url = site
    page.goto(url)
    shows(page, "runbook", "add", "hint", "page", "index")
    # A place move is refused because of a dependency: the form offers to move both.
    click(page, f"Place 4 of {tid(f, 'page')}: move to another place")
    ask = page.get_by_role("dialog", name="Move to place")
    ask.wait_for()
    page.get_by_role("spinbutton").fill("5")
    click(page, "Move")
    ask.get_by_role("button", name="Move both", exact=True).wait_for()
    # The person changes the number: the offer becomes the plain move to the typed place again.
    page.get_by_role("spinbutton").fill("2")
    ask.get_by_role("button", name="Move", exact=True).wait_for()
    ask.get_by_label("Why (optional)").fill("the typed place stays")
    # That press is refused for another reason: the server is down (the move route aborts; the reads still work).
    page.route("**/roadmap/order/move", lambda route: route.abort())
    click(page, "Move")
    page.get_by_role("alert").get_by_text("The task was not moved.").wait_for()
    ask.wait_for(state="attached", timeout=5000)  # decided in the same render as the box; the 5 s is a safety net
    assert ask.get_by_role("button", name="Move both", exact=True).count() == 0, (
        "the old dependency offer came back: a press would move both to the old place, not the typed 2")
    assert page.get_by_role("spinbutton").input_value() == "2"
    assert ask.get_by_label("Why (optional)").input_value() == "the typed place stays"
    page.unroute("**/roadmap/order/move")
    click(page, "Move")  # the typed place and the reason, now that the server answers
    shows(page, "runbook", "page", "add", "hint", "index")
    assert "the typed place stays" in f.sql("SELECT detail FROM audit_event WHERE action = 'moved task'")[0]["detail"]
