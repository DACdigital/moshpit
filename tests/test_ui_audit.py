"""The Audit page: a detail wider than its column opens in full on a tap or on Enter.

The cell cuts the detail and only the hover tooltip showed the rest of it, so on a phone the end of a long detail
could never be read: there is no hover there. Every row that has a detail gets a button that opens the whole detail
in a dialog. Checked at phone and desktop width: the dialog holds all of it and cuts nothing, the page does not
scroll sideways, the filters still filter, and on a phone the button is a 44 px target.

The tests under "Load older" are that page and the states around it: the rows it brought stay through a live event
(none twice, none missing) and the next page is still asked for where they end, unless more rows came in than one
page holds; an answer for a project that was left is dropped; two fast clicks send one request, a failed load says
so and can be tried again, and filters that match nothing say so.

Skipped when playwright, a browser or ui/dist is missing."""

import json
from pathlib import Path

import pytest

from moshpit import audit, db
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import WAIT_S, until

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
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield base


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


# ---- "Load older", the live event and the states around it -------------------------------------------------------
# The demo log holds only seven rows, so the first page and the "Load older" page are served by the test, the way the
# long-id test above serves the long id. Ids are the row keys the page dedupes by; object ids (E-<id>) are what the
# rows show, so a test can ask for a row by its text.


def _event(eid: int) -> dict:
    """One audit row as the API sends it."""
    return {"id": eid, "ts": f"2026-12-25T10:{eid % 60:02d}:00", "actor_type": "human", "actor_id": "local",
            "action": "recorded", "object_type": "task", "object_id": f"E-{eid}", "detail": {}}


NEWEST = [_event(30), _event(29), _event(28)]      # the first page before the live event; the next page starts at 27
AFTER_LIVE = [_event(31), _event(30), _event(29)]  # the first page after a live event added row 31; next page at 28
OLDER = [_event(27), _event(26)]                   # what "Load older" asks for with cursor 28
OLDEST = [_event(25)]                              # the page after OLDER, for the tests where more remain
AFTER_GAP = [_event(200), _event(199)]             # the first page after more new rows than one page holds
OTHER = "other"                                    # a second project, only as far as its audit page needs one
OTHER_ROWS = [{**_event(90), "object_id": "OTHER-1"}]


def _serve_json(route, items: list, next_cursor) -> None:
    route.fulfill(status=200, content_type="application/json",
                  body=json.dumps({"items": items, "nextCursor": next_cursor}))


def _live_frame() -> str:
    """One project event on the stream, in the format the server sends it."""
    return f"event: task\ndata: {json.dumps({'kind': 'task', 'project_id': DEMO_ID})}\n\n"


def open_routed(browser, viewport):
    """A page at the audit viewport, with touch as open_audit sets it, for a test that routes its own pages. The test
    sets its routes and does the goto itself."""
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    return ctx, ctx.new_page()


def load_older(page):
    return page.get_by_role("button", name="Load older")


def event_row(page, eid: int):
    return page.locator(ROWS, has_text=f"E-{eid}")


def open_live(page, server, firsts: list, older, hold_older: bool = False):
    """Open the audit page with its pages served by the test. `firsts` holds the first-page answers: the first one until
    a live event is sent, then the next one (the last one repeats). Not one per request: the page asks twice while it
    opens. `older` maps a cursor to (items, next cursor). Returns the cursors asked for, the held "Load
    older" requests and a function that sends one live event."""
    asked, held, stream, sent = [], [], [], {"live": 0}

    def audit(route):
        url = route.request.url
        if f"/{OTHER}/" in url:
            _serve_json(route, OTHER_ROWS, None)
            return
        if "cursor=" not in url:
            items = firsts[min(sent["live"], len(firsts) - 1)]
            _serve_json(route, items, items[-1]["id"])
            return
        cursor = int(url.split("cursor=")[1].split("&")[0])
        asked.append(cursor)
        if hold_older:
            held.append(route)
        else:
            _serve_json(route, *older[cursor])

    page.route("**/audit?*", audit)
    page.route("**/events*", stream.append)  # the live stream is held until the test sends an event through it
    page.goto(f"{server}/#{AUDIT}")
    page.wait_for_selector(ROWS)

    def live():
        until(lambda: stream, "the live stream was held", observe=lambda: len(stream), pump=pump(page))
        sent["live"] += 1
        stream.pop(0).fulfill(status=200, content_type="text/event-stream", body=_live_frame())

    return asked, held, live


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_older_rows_survive_a_live_event(browser, server, viewport):
    """A live event refetches the first page. The rows "Load older" brought must stay — none twice, none missing — and
    the next "Load older" asks for what comes after them, not after the first page."""
    ctx, page = open_routed(browser, viewport)
    try:
        asked, _held, live = open_live(page, server, [NEWEST, AFTER_LIVE], {28: (OLDER, 26), 26: (OLDEST, None)})
        load_older(page).click()
        event_row(page, 26).wait_for()
        live()
        event_row(page, 31).wait_for()  # the live event refetched the first page
        for eid in (31, 30, 29, 28, 27, 26):
            assert event_row(page, eid).count() == 1, f"row E-{eid} is missing or shown twice after the live event"
        assert shown(page) == "6 of 6"
        assert "E-31" in page.locator(ROWS).first.text_content(), "the newest row is not first after the live event"
        load_older(page).click()
        event_row(page, 25).wait_for()
        assert asked == [28, 26], f"the pages asked for: {asked}"
        load_older(page).wait_for(state="detached")
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_load_older_stays_gone_after_a_live_event_once_everything_is_loaded(browser, server, viewport):
    ctx, page = open_routed(browser, viewport)
    try:
        _asked, _held, live = open_live(page, server, [NEWEST, AFTER_LIVE], {28: (OLDER, None)})
        load_older(page).click()
        load_older(page).wait_for(state="detached")
        live()
        event_row(page, 31).wait_for()
        assert load_older(page).count() == 0, "the live event brought Load older back with everything loaded"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_more_new_rows_than_a_page_holds_leave_no_hole(browser, server, viewport):
    """The refetched first page does not reach the rows on screen: they are dropped, so nothing is missing between two
    rows without a sign, and "Load older" goes on from the new page."""
    ctx, page = open_routed(browser, viewport)
    try:
        asked, _held, live = open_live(page, server, [NEWEST, AFTER_GAP], {28: (OLDER, 26), 199: (OLDEST, None)})
        load_older(page).click()
        event_row(page, 26).wait_for()
        live()
        event_row(page, 200).wait_for()
        assert shown(page) == "2 of 2", "rows older than the gap are still on the page"
        load_older(page).click()
        event_row(page, 25).wait_for()
        assert asked == [28, 199], f"the pages asked for: {asked}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_an_older_page_asked_for_before_the_gap_is_dropped(browser, server, viewport):
    ctx, page = open_routed(browser, viewport)
    try:
        _asked, held, live = open_live(page, server, [NEWEST, AFTER_GAP], {}, hold_older=True)
        load_older(page).click()
        live()
        event_row(page, 200).wait_for()
        _serve_json(held[0], OLDER, 26)
        until(lambda: load_older(page).is_enabled(), "the older request ended", pump=pump(page))
        assert shown(page) == "2 of 2", "the late older page was added after the gap"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_late_answer_for_the_project_left_does_not_empty_the_new_one(browser, server, viewport):
    """"Load older" is still in flight when another project is opened: its answer must not touch the new page."""
    ctx, page = open_routed(browser, viewport)
    try:
        _asked, held, _live = open_live(page, server, [NEWEST], {}, hold_older=True)
        load_older(page).click()
        until(lambda: held, "the older request was held", pump=pump(page))
        page.goto(f"{server}/#/p/{OTHER}/audit")
        page.locator(ROWS, has_text="OTHER-1").wait_for()
        with page.expect_response(lambda r: "cursor=" in r.url) as late:
            _serve_json(held[0], OLDER, None)
        late.value.finished()
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert page.locator(ROWS, has_text="OTHER-1").count() == 1, "the late answer emptied the new project's page"
        assert event_row(page, 27).count() == 0
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_two_fast_clicks_on_load_older_send_one_request(browser, server, viewport):
    """The second click lands while the first request is still in flight: one request goes out, the button is busy
    meanwhile, and the older rows arrive once."""
    ctx, page = open_routed(browser, viewport)
    try:
        held = []

        def audit(route):
            if "cursor=" in route.request.url:
                held.append(route)  # the older page stays in flight until the test releases it
            else:
                _serve_json(route, NEWEST, NEWEST[-1]["id"])

        page.route("**/audit?*", audit)
        page.goto(f"{server}/#{AUDIT}")
        page.wait_for_selector(ROWS)
        button = load_older(page)
        button.click()
        button.click(force=True)  # a second fast click while the first request is still in flight
        assert len(held) == 1, f"two fast clicks sent {len(held)} requests"
        until(lambda: button.is_disabled(), "the Load older button is busy while it loads", pump=pump(page))  # the usual wait (tests/waiting.py)
        for route in held:
            _serve_json(route, OLDER, None)
        event_row(page, 26).wait_for()
        assert page.locator(ROWS).count() == 5, "the older rows did not arrive once"
        assert shown(page) == "5 of 5", "the older rows arrived twice"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_failed_load_older_shows_the_error_and_can_be_tried_again(browser, server, viewport):
    """The older page fails once: the page says so, the rows on it stay, and the button tries again."""
    ctx, page = open_routed(browser, viewport)
    try:
        attempts = {"cursor": 0}

        def audit(route):
            if "cursor=" in route.request.url:
                attempts["cursor"] += 1
                if attempts["cursor"] == 1:
                    route.fulfill(status=500, content_type="application/json",
                                  body=json.dumps({"error": {"code": "HTTP_500", "message": "the log did not answer"}}))
                else:
                    _serve_json(route, OLDER, None)
            else:
                _serve_json(route, NEWEST, NEWEST[-1]["id"])

        page.route("**/audit?*", audit)
        page.goto(f"{server}/#{AUDIT}")
        page.wait_for_selector(ROWS)
        load_older(page).click()
        alert = page.locator("main.content").get_by_role("alert")
        alert.wait_for(state="visible", timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
        text = alert.text_content() or ""
        assert "Could not load older rows" in text and "the log did not answer" in text, f"the error says: {text!r}"
        assert page.locator(ROWS).count() == 3, "the failed load took the rows away"
        button = load_older(page)
        assert button.is_enabled(), "the button cannot be tried again after a failure"
        button.click()
        event_row(page, 26).wait_for()
        assert page.locator(ROWS).count() == 5, "the second try did not bring the older rows"
        assert shown(page) == "5 of 5"
        alert.wait_for(state="hidden")
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_filters_that_match_nothing_say_so(browser, server, viewport):
    """A search or filter that matches no row says so, instead of leaving an empty table on the page."""
    ctx, page = open_audit(browser, server, viewport)
    try:
        assert page.locator(ROWS).count() == TOTAL
        page.get_by_label("Search").fill("nothing-matches-this")
        page.locator("main.content").get_by_text("No rows match").wait_for(state="visible", timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
        assert page.locator(ROWS).count() == 0, "the empty table is still on the page"
        assert shown(page) == f"0 of {TOTAL}"
        page.get_by_label("Search").fill("")
        assert page.locator(ROWS).count() == TOTAL
        assert shown(page) == f"{TOTAL} of {TOTAL}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_search_finds_an_agent_by_the_stage_name_the_who_column_shows(browser, server, viewport):
    """The "Who" column shows a known agent by its stage name ("Garage Gus" for A-05, "Riff Raff" for A-01), and the
    search box has to find that name: a person types the name the page shows. The id still finds the rows."""
    ctx, page = open_audit(browser, server, viewport)
    try:
        # The cell shows the stage name once the project detail has loaded; until then it shows the type and the id.
        # The test waits for the names (WAIT_S, the usual limit in tests/waiting.py; they arrive well under it).
        gus = page.locator(ROWS, has_text="Garage Gus")
        riff = page.locator(ROWS, has_text="Riff Raff")
        gus.first.wait_for(state="visible", timeout=WAIT_S * 1000)
        assert gus.count() == 3, "the three rows raised by A-05 do not show its stage name"
        riff.first.wait_for(state="visible", timeout=WAIT_S * 1000)
        assert riff.count() == 2, "the two rows seeded for A-01 do not show its stage name"
        # The stage name as a person types it, in lower case: those rows stay and the rest goes.
        page.get_by_label("Search").fill("garage gus")
        assert shown(page) == "3 of 7", "searching the stage name the Who column shows does not keep its rows"
        assert page.locator(ROWS).count() == 3
        page.get_by_label("Search").fill("riff raff")
        assert shown(page) == "2 of 7", "searching the other stage name does not keep its rows"
        assert page.locator(ROWS).count() == 2
        # The id still finds the rows, as it did before: the same two counts, found by the id itself.
        page.get_by_label("Search").fill("A-05")
        assert shown(page) == "3 of 7", "searching the id no longer finds the agent's rows"
        page.get_by_label("Search").fill("A-01")
        assert shown(page) == "2 of 7", "searching the id no longer finds the other agent's rows"
        page.get_by_label("Search").fill("")
        assert shown(page) == f"{TOTAL} of {TOTAL}", "clearing the search did not bring the rows back"
    finally:
        close_page(page)
        ctx.close()
