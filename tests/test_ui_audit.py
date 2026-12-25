"""The Audit page: a detail wider than its column opens in full on a tap or on Enter.

The cell cuts the detail and only the hover tooltip showed the rest of it, so on a phone the end of a long detail
could never be read: there is no hover there. Every row that has a detail gets a button that opens the whole detail
in a dialog. Checked at phone and desktop width: the dialog holds all of it and cuts nothing, the page does not
scroll sideways, the filters still filter, and on a phone the button is a 44 px target.

Skipped when playwright, a browser or ui/dist is missing."""

import socket
import threading
from pathlib import Path

import pytest

from moshpit import audit, db
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
AUDIT = f"/p/{DEMO_ID}/audit"
ROWS = "table.t tbody tr"
COUNT = "span.plain"
FULL = "pre.snap"  # the whole detail, in the dialog
# A detail far wider than the 360 px column, so the cell has to cut it. MARKER is the part of it a search finds.
NOTE = ("the checkout totals did not match the cart, so the whole price block has to be written again before the "
        "migration runs")
LONG = {"note": NOTE, "task": "T-1"}
MARKER = "price block has to be written again"
# What the page holds: the four demo rows (three approvals raised by an agent, the project created by a human) and
# the three rows _seed adds.
TOTAL = 7


def _seed(path: Path) -> None:
    """Three audit rows next to the demo ones: one with a detail far wider than the column, one with a short detail, so
    the filters have something to tell apart, and one with no detail at all, which has nothing to open."""
    conn = db.connect(path)
    try:
        audit.record(conn, DEMO_ID, "decided pass", "task", "T-1", LONG, actor_type="human", actor_id="local")
        audit.record(conn, DEMO_ID, "commented", "question", "Q-1", {"text": "waiting for an answer"},
                     actor_type="agent", actor_id="A-01")
        audit.record(conn, DEMO_ID, "archived", "question", "Q-9", None, actor_type="agent", actor_id="A-01")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("audit")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    # A task left in building or review is work the server takes up again at boot: the run it starts writes audit rows
    # of its own, and the page then holds more rows than this test seeded. Nothing here is about runs, so every task is
    # done and the log holds only what the demo seed and _seed write.
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    _seed(path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port,
                                        log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    until(lambda: srv.started, "the test server started")
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=5)


def open_audit(browser, base_url, viewport):
    """The audit page at `viewport`, with the rows on it. Touch is on at phone width and off at desktop width."""
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    page.goto(f"{base_url}/#{AUDIT}")
    page.wait_for_selector(ROWS)
    page.wait_for_selector(COUNT)
    return ctx, page


def sideways(page) -> int:
    """How far the page sticks out to the right of the window. 0 or less means no sideways scroll."""
    return page.evaluate("document.scrollingElement.scrollWidth - innerWidth")


def shown(page) -> str:
    """The "N of M" line under the filters. text_content, not inner_text: the line is shown in upper case."""
    return " ".join(page.locator(COUNT).text_content().split())


def detail_button(page):
    """The button of the row that holds the long detail."""
    return page.locator(ROWS, has_text=MARKER).first.get_by_role("button")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
@pytest.mark.parametrize("open_with", ["tap", "enter"], ids=["tap", "enter"])
def test_the_full_detail_opens_on_tap_or_enter(browser, server, viewport, open_with):
    ctx, page = open_audit(browser, server, viewport)
    try:
        button = detail_button(page)
        assert button.count() == 1, "the row with the long detail has no button to open it"
        # The cell cuts the detail: that is the bug, and what makes the dialog worth having. The column keeps its cap,
        # so a long detail cannot widen the table either.
        cell = button.evaluate("el => [el.scrollWidth - el.clientWidth, el.clientWidth]")
        assert cell[0] > 0, f"the detail is not cut off in the cell at {viewport['width']} px, so this proves nothing"
        assert cell[1] <= 360, f"the detail column grew past its cap at {viewport['width']} px: {cell}"
        # A touch target the phone rule in app.css asks for: at least 44 px high where a finger taps, under 900 px as
        # the rule itself is written. Above it the row keeps the height it had and a mouse or the keyboard reaches it.
        box = button.bounding_box()
        assert box is not None, "the detail button has no box on the page"
        if viewport["width"] <= 900:
            assert box["height"] >= 44, (
                f"the detail button is {box['height']} px tall at {viewport['width']} px, under the 44 px touch rule")
        assert sideways(page) <= 0, f"the page scrolls sideways at {viewport['width']} px before the dialog opens"
        if open_with == "tap":
            button.click()
        else:
            button.focus()
            page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        assert NOTE in dialog.text_content(), "the dialog does not hold the whole detail"
        # Nothing is cut off in the dialog: the text wraps and fits, so all of it is on screen at once.
        clipped = dialog.locator(FULL).evaluate(
            "el => [el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight]")
        assert max(clipped) <= 1, f"the detail is still cut off in the dialog at {viewport['width']} px: {clipped}"
        assert sideways(page) <= 0, f"the dialog made the page scroll sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


def test_the_cut_detail_keeps_its_cap_when_the_column_has_room(browser, server):
    """The browser does not hold a table cell to its max-width: spare table width goes into the column too. A wide
    window always has some; a narrower one has it while the other columns are short (the agent names not yet loaded)."""
    ctx, page = open_audit(browser, server, {"width": 1920, "height": 900})
    try:
        column = page.locator("table.t th", has_text="Detail").evaluate("el => el.getBoundingClientRect().width")
        assert column > 360, f"the column has no spare room ({column} px), so this proves nothing"
        width = detail_button(page).evaluate("el => el.clientWidth")
        assert width <= 360, f"the cut detail grew past its cap: {width} px"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_dialog_closes_and_gives_the_focus_back(browser, server, viewport):
    ctx, page = open_audit(browser, server, viewport)
    try:
        button = detail_button(page)
        button.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        assert button.evaluate("el => el === document.activeElement"), "Escape closed the dialog but left the focus"
        button.click()
        dialog.wait_for(state="visible")
        dialog.get_by_role("button", name="Close").click()
        dialog.wait_for(state="hidden")
        assert page.get_by_role("dialog").count() == 0, "the dialog is still on the page"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_row_with_no_detail_has_nothing_to_open(browser, server, viewport):
    """A row whose detail is empty gets no control: without the early return it would carry a 44 px target that opens
    an empty dialog."""
    ctx, page = open_audit(browser, server, viewport)
    try:
        row = page.locator(ROWS, has_text="Q-9")
        assert row.count() == 1, "the row with no detail is not on the page"
        assert row.get_by_role("button").count() == 0, "a row with no detail got a button that opens nothing"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_filters_still_filter_and_the_row_they_leave_still_opens(browser, server, viewport):
    ctx, page = open_audit(browser, server, viewport)
    try:
        assert page.locator(ROWS).count() == TOTAL, "the page does not hold every row"
        assert shown(page) == f"{TOTAL} of {TOTAL}"
        page.get_by_label("Actor").select_option("human")
        assert page.locator(ROWS).count() == 2
        assert shown(page) == "2 of 7"
        page.get_by_label("Object").select_option("task")
        assert page.locator(ROWS).count() == 1
        assert shown(page) == "1 of 7"
        # The one row left is the row with the long detail, and it still opens in full.
        assert detail_button(page).count() == 1
        detail_button(page).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        assert NOTE in dialog.text_content(), "the dialog does not hold the whole detail"
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        page.get_by_label("Object").select_option("")
        page.get_by_label("Actor").select_option("")
        assert shown(page) == f"{TOTAL} of {TOTAL}"
        page.get_by_label("Search").fill(MARKER)
        assert page.locator(ROWS).count() == 1
        assert shown(page) == "1 of 7"
        page.get_by_label("Search").fill("Q-1")
        assert shown(page) == "1 of 7"
        assert page.locator(ROWS, has_text="commented").count() == 1
        page.get_by_label("Search").fill("")
        assert page.locator(ROWS).count() == TOTAL
        assert shown(page) == f"{TOTAL} of {TOTAL}"
    finally:
        close_page(page)
        ctx.close()

@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_long_id_with_no_spaces_wraps_in_the_dialog(browser, server, viewport):
    """The line above the detail names the actor and the object. An id with no break point must wrap there, or the
    dialog scrolls sideways. The id is put into the server's answer, so the shared rows stay as they are."""
    long_id = "x" * 180

    def with_long_id(route):
        response = route.fetch()
        body = response.json()
        for item in body["items"]:
            if item["detail"] == LONG:
                item["object_id"] = long_id
        route.fulfill(response=response, json=body)

    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    try:
        page.route("**/audit?*", with_long_id)
        page.goto(f"{server}/#{AUDIT}")
        detail_button(page).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        line = dialog.locator("p")
        assert long_id in line.text_content(), "the long id is not in the dialog, so this proves nothing"
        for name, part in (("line", line), ("dialog", dialog)):
            over = part.evaluate("el => el.scrollWidth - el.clientWidth")
            assert over <= 1, f"the {name} scrolls sideways by {over} px at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()
