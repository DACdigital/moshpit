"""The Tasks level of the roadmap timeline in a browser: the list, the rows, the selected task and the drawn waits.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from moshpit import db  # noqa: E402
from tests.tasks_seed import seed, stress  # noqa: E402
from tests.test_ui_time import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo  # noqa: E402
from tests.ui_routes import close_page  # noqa: E402
from tests.ui_server import serve  # noqa: E402

# What a picture must not have: a box name cut off, a line behind a box or over a row name, a page that scrolls sideways.
FAULTS = """() => {
  const boxes = [...document.querySelectorAll('.tl-task')]
  const cut = boxes.filter((b) => b.scrollHeight > b.clientHeight + 1 || b.scrollWidth > b.clientWidth + 1).length
  let crossed = 0
  for (const path of document.querySelectorAll('.tl-waits path')) for (let l = 0; l < path.getTotalLength(); l += 3) {
    const p = path.getPointAtLength(l)
    if (boxes.some((b) => p.x > b.offsetLeft + 1 && p.x < b.offsetLeft + b.offsetWidth - 1
        && p.y > b.offsetTop + 1 && p.y < b.offsetTop + b.offsetHeight - 1)) { crossed++; break }
  }
  return { boxes: boxes.length, cut, crossed, sideways: document.documentElement.scrollWidth > window.innerWidth }
}"""


@contextlib.contextmanager
def site(tmp_path, phases=None):
    """The roadmap page over the invented roadmap. It is written after the start: a start marks a task that was being
    built with no run as stuck."""
    from moshpit.api import create_app

    path = tmp_path / "db.sqlite"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        seed(path, Path(app.state.runs.data_dir), phases)
        yield f"{base}/#/p/{DEMO_ID}/roadmap"


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    with site(tmp_path_factory.mktemp("timeline")) as address:
        yield address


@pytest.fixture
def open_at(browser, url):  # noqa: F811
    pages = []

    def go(width, to=url):
        page = browser.new_page(viewport={"width": width, "height": 800})
        pages.append(page)
        page.goto(to)
        page.get_by_role("group", name="Layout").wait_for()
        return page

    yield go
    for p in pages:
        p.close()


def listed(page):
    page.get_by_role("button", name="List", exact=True).click()
    return page


def box(page, name):
    return page.locator(".tl-task", has_text=name)


def test_a_wide_screen_opens_in_rows_at_now_and_a_phone_in_the_list(open_at):
    wide = open_at(1280)
    box(wide, "Save a draft").wait_for()
    wide.get_by_role("button", name="Rows", pressed=True, exact=True).wait_for()
    now = wide.locator(".tl-now").bounding_box()
    scroller = wide.locator(".tl-box").bounding_box()
    assert scroller["x"] < now["x"] < scroller["x"] + scroller["width"]
    assert "step 1" in box(wide, "Save a draft").inner_text() and "being built" in box(wide, "Save a draft").inner_text()
    phone = open_at(390)
    phone.get_by_role("button", name="List", pressed=True, exact=True).wait_for()
    phone.get_by_role("heading", name="Answer a ticket").wait_for()
    phone.get_by_role("heading", name="1. Write an answer").wait_for()
    assert phone.locator(".tl-box").count() == 0


@pytest.mark.parametrize("width", [1280, 390])
def test_a_done_milestone_is_one_bar_until_its_rows_are_asked_for(open_at, width):
    page = open_at(width)
    button = page.get_by_role("button", name="Show 4 functionalities")
    button.wait_for()
    assert page.get_by_text("Spam filter", exact=True).count() == 0
    button.click()
    page.get_by_text("Spam filter", exact=True).wait_for()
    page.get_by_role("button", name="Hide 4 functionalities").click()
    page.get_by_text("Spam filter", exact=True).wait_for(state="detached")


def test_a_selected_task_names_what_it_waits_for_and_makes_those_lines_strong(open_at):
    page = open_at(1280)
    assert page.locator(".tl-waits path.hot").count() == 0
    box(page, "Summary page").click()
    line = page.locator(".tl-selected")
    line.get_by_text("Summary page").first.wait_for()
    assert "Daily summary, step 1 See the day" in line.inner_text()
    assert "Waits for: Send by mail" in line.inner_text()
    assert page.locator(".tl-waits path.hot").count() == 1
    assert line.get_by_role("link", name="Open task").get_attribute("href").endswith("/outcomes?task=T-121")
    page.keyboard.press("Escape")
    line.wait_for(state="detached")


@pytest.mark.parametrize("width", [1280, 390])
def test_nothing_is_cut_and_no_line_runs_behind_a_box(browser, tmp_path, open_at, width):  # noqa: F811
    with site(tmp_path, [("Everything at once", stress())]) as address:
        page = open_at(width, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        box(page, "The core piece of everything").wait_for()
        box(page, "The core piece of everything").click()
        got = page.evaluate(FAULTS)
        assert got == {"boxes": 24, "cut": 0, "crossed": 0, "sideways": False}
        assert page.locator(".tl-waits path").count() >= 8
        page.close()


def test_phone_rows_keep_the_milestone_and_row_names_on_screen_while_scrolling(open_at):
    page = open_at(390)
    page.get_by_role("button", name="Rows", exact=True).click()
    box(page, "Save a draft").wait_for()
    scroller = page.locator(".tl-box")
    for left in (250, 450, 700):
        scroller.evaluate("(e, x) => { e.scrollLeft = x }", left)
        inside = scroller.bounding_box()
        for name in ("Answer a ticket", "Answer from one page"):
            label = page.locator(".tl-name, .tl-mile", has_text=name).first
            label.wait_for()
            page.wait_for_function(
                "([n, x]) => [...document.querySelectorAll('.tl-name, .tl-mile div')].some((e) => e.textContent.includes(n)"
                " && Math.abs(e.getBoundingClientRect().left - x) < 40)", arg=[name, inside["x"]])


def test_the_boxes_are_reached_with_tab_row_by_row_and_enter_selects(open_at):
    page = open_at(1280)
    box(page, "List page").focus()
    page.keyboard.press("Tab")
    assert "Sort by age" in page.evaluate("document.activeElement.textContent")
    page.keyboard.press("Enter")
    page.locator(".tl-selected").get_by_text("Sort by age").first.wait_for()


@pytest.mark.parametrize("width", [1280, 390])
def test_the_list_names_each_step_and_the_state_of_its_tasks(open_at, width):
    page = listed(open_at(width))
    page.get_by_role("heading", name="1. Write an answer").wait_for()
    card = page.locator(".tl-card", has_text="Answer a ticket").first
    assert "being built" in card.locator(".tl-item", has_text="Save a draft").inner_text()
    assert card.locator(".tl-item", has_text="Save a draft").get_attribute("href").endswith("/outcomes?task=T-111")
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")


def test_the_list_keeps_the_step_note_of_a_task_that_covers_every_step(browser, tmp_path, open_at):  # noqa: F811
    """The box of a Rows view says nothing when its task covers every step of the row; the list stands under the
    first step alone, so it keeps the note and the reader sees which steps the task stands for."""
    rows = [("One milestone", [("A whole row", ["First step", "Second step"],
                                [("The whole row task", "q", 1, 0)], [])])]
    with site(tmp_path, rows) as address:
        conn = db.connect(tmp_path / "db.sqlite")
        conn.execute("UPDATE task SET covers = '[1, 2]' WHERE project_id = ? AND title = 'The whole row task'", (DEMO_ID,))
        conn.commit()
        conn.close()
        page = listed(open_at(390, address))
        item = page.locator(".tl-item", has_text="The whole row task")
        item.wait_for()
        assert "(steps 1-2)" in item.inner_text(), f"the list lost the step note: {item.inner_text()!r}"
        page.get_by_role("button", name="Rows", exact=True).click()
        task = box(page, "The whole row task")
        task.wait_for()
        assert "step" not in task.inner_text(), "the box says nothing when the task covers every step"
        page.close()


def test_the_page_says_where_the_order_of_the_tasks_is_changed(open_at):
    page = open_at(390)
    link = page.get_by_role("link", name="Change what comes next in Order")
    assert link.get_attribute("href").endswith("/roadmap/order")


def test_no_functionality_has_move_buttons_and_one_without_tasks_says_so(browser, tmp_path, open_at):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], [])]
    with site(tmp_path, [("Later work", rows)]) as address:
        page = open_at(390, address)
        page.locator(".tl-card", has_text="Export").get_by_text("No tasks yet").wait_for()
        assert page.get_by_role("button", name="Move ").count() == 0
        page.close()


@pytest.mark.parametrize("task, style, token", [
    ("List page", "solid", "--acid"),                # works now
    ("Sort by customer", "solid", "--cyan"),         # being built
    ("Send by mail", "dashed", "--paused"),          # waiting
    ("Reopen on a new mail", "solid", "--danger"),   # blocked
    ("Take button", "double", "--amber"),            # built, not checked
])
def test_a_task_of_the_list_has_the_edge_of_its_state(open_at, task, style, token):
    page = open_at(390)
    edge = page.locator(".tl-item", has_text=task).evaluate(
        "(e) => { const s = getComputedStyle(e); return [s.borderLeftStyle, parseFloat(s.borderLeftWidth) > 0,"
        " s.borderLeftColor] }")
    colour = page.evaluate("(t) => { const e = document.body.appendChild(document.createElement('i'));"
                           " e.style.color = `var(${t})`; return getComputedStyle(e).color }", token)
    assert edge == [style, True, colour]


LONG = "Answer a ticket from one page with files and templates, and see what happened to it before"

# A milestone's words are whole: none is cut off by its bar or by the edge of the box.
CUT = """() => {
  const edge = document.querySelector('.tl-box').getBoundingClientRect().right
  return [...document.querySelectorAll('.tl-mbar b, .tl-mbar small, .tl-mile:not(.tl-sizer) div, .tl-wrap.phone .tl-name')]
    .filter((e) => {
      const r = e.getBoundingClientRect()
      const bar = e.closest('.tl-mbar')?.getBoundingClientRect()
      return e.scrollWidth > e.clientWidth + 1 || (bar ? r.bottom > bar.bottom + 1 : r.right > edge + 1)
    }).map((e) => e.textContent)
}"""


@pytest.mark.parametrize("width", [1280, 390])
def test_a_long_milestone_name_is_never_cut(browser, tmp_path, open_at, width):  # noqa: F811
    one = [("Has one task", ["Do it"], [("Its task", "q", 1, 0)], [])]
    with site(tmp_path, [(LONG, one)]) as address:
        page = open_at(width, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        box(page, "Its task").wait_for()
        page.get_by_text("0 of 1 tasks done").first.wait_for()
        assert page.evaluate(CUT) == []
        assert page.evaluate("() => { const t = document.querySelector('.tl-task').getBoundingClientRect();"
                             " return [...document.querySelectorAll('.tl-mbar, .tl-mile:not(.tl-sizer) div')]"
                             ".every((e) => e.getBoundingClientRect().bottom <= t.top) }")
        page.close()


def test_pinned_names_follow_a_narrower_screen(open_at):
    page = open_at(390)
    page.get_by_role("button", name="Rows", exact=True).click()
    box(page, "Save a draft").wait_for()
    page.set_viewport_size({"width": 320, "height": 800})
    page.wait_for_function("() => { const b = document.querySelector('.tl-box');"
                           " return getComputedStyle(document.querySelector('.tl-wrap')).getPropertyValue('--view') === b.clientWidth + 'px' }")


SIX_COLUMNS = [("Six columns", [("One row", [f"Step number {n}" for n in range(1, 7)],
                 [(f"Done piece {n}", "w", n, n - 1) for n in range(1, 6)] + [("The open piece", "q", 6, 5)], [])])]

# Where "Now" sits inside the frame: the head must be wholly between the frame's edges.
NOW_FRAME = """() => {
  const sc = document.querySelector('.tl-box')
  const now = document.querySelector('.tl-head.now')
  const b = sc.getBoundingClientRect(), n = now.getBoundingClientRect()
  return { inside: n.left >= b.left - 1 && n.right <= b.right + 1,
           nowLeft: Math.round(n.left - b.left), scrollLeft: Math.round(sc.scrollLeft), frame: Math.round(b.width) }
}"""


def test_narrowing_the_window_to_a_phone_keeps_now_in_the_frame(browser, tmp_path, open_at):  # noqa: F811
    """A window narrowed from 1600 to a phone re-scrolls Rows with the width measured before the narrowing: the
    scroll lands past "Now" and the pinned names hold that scroll for ever. The scroll waits for the measurement
    that matches the frame."""
    with site(tmp_path, SIX_COLUMNS) as address:
        page = open_at(1600, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        page.locator(".tl-task").nth(5).wait_for()
        # Measure the wide frame before the window narrows: the test starts from the state its docstring describes,
        # and before the observer fires the rows sit at their natural width. 5 s is a safety net, its expiry is the failure.
        page.wait_for_function("() => document.querySelector('.tl').getBoundingClientRect().width"
                               " === document.querySelector('.tl-box').clientWidth", timeout=5000)
        page.set_viewport_size({"width": 390, "height": 800})
        page.wait_for_function("() => [...document.querySelectorAll('.tl-task')]"
                               ".every((e) => Math.round(e.getBoundingClientRect().width) === 112)")
        got = page.evaluate(NOW_FRAME)
        assert got["inside"], f"the narrowed window leaves Now off the frame: {got}"
        page.close()


def test_first_open_at_phone_width_puts_now_in_the_frame(browser, tmp_path, open_at):  # noqa: F811
    """The first phone open paints before the frame is measured: the scroll waits for the measurement that matches
    the frame, and "Now" is in it from the first paint. Six columns at 390 never fit, so the boxes keep the fixed
    112 px and the row heights never change — only the measured width re-runs the scroll."""
    with site(tmp_path, SIX_COLUMNS) as address:
        page = open_at(390, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        page.locator(".tl-task").nth(5).wait_for()
        # The scroll settles within a frame after the ResizeObserver; 5 s is a safety net, its expiry is the failure.
        page.wait_for_function("() => { const sc = document.querySelector('.tl-box');"
                               " const n = document.querySelector('.tl-head.now'); if (!sc || !n) return false;"
                               " const b = sc.getBoundingClientRect(), r = n.getBoundingClientRect();"
                               " return r.left >= b.left - 1 && r.right <= b.right + 1 }", timeout=5000)
        page.close()


def test_a_row_without_tasks_says_so(browser, tmp_path, open_at):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], [])]
    with site(tmp_path, [("Later work", rows)]) as address:
        page = open_at(1280, address)
        page.locator(".tl-names .tl-name", has_text="Export").get_by_text("no tasks yet").wait_for()
        page.close()


def test_an_empty_phase_says_its_name_without_its_id(browser, tmp_path, open_at):  # noqa: F811
    """The "no tasks yet" line of the Rows view names the phase by its name alone: the reader sees the id as noise."""
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], [])]
    with site(tmp_path, [("Full phase", rows), ("Empty phase", [])]) as address:
        page = open_at(1280, address)
        line = page.locator(".tl-empty", has_text="Empty phase")
        line.get_by_text("no tasks yet").wait_for()
        text = line.inner_text()
        assert "M2" not in text, f"the empty phase line shows its id: {text!r}"
        page.close()


def test_the_list_says_why_a_functionality_cannot_move(browser, tmp_path, open_at):  # noqa: F811
    def one(title, state="q", after=()):
        return (title, ["Do it"], [(f"Task of {title}", state, 1, 0)], list(after))

    rows = [one("Stuck one", "x"), one("Waits on it", after=["Stuck one"]), one("Asks"), one("Marked by you", "u"),
            one("Loop a"), one("Loop b", after=["Loop a"])]
    with site(tmp_path, [("Later work", rows)]) as address:
        conn = db.connect(tmp_path / "db.sqlite")
        conn.execute("UPDATE roadmap_item SET after_items = '[\"R-6\"]' WHERE project_id = ? AND id = 'R-5'", (DEMO_ID,))
        conn.execute("UPDATE roadmap_item SET human_done = 1 WHERE project_id = ? AND id = 'R-4'", (DEMO_ID,))
        task = conn.execute("SELECT id FROM task WHERE project_id = ? AND item_id = 'R-3'", (DEMO_ID,)).fetchone()[0]
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode,"
                     " created_at) VALUES (?, 'AP-90', 'u90', 'question', 'Q', ?, '{\"blocking\": true}', 'human', 'human', 't')",
                     (DEMO_ID, task))
        conn.commit()
        conn.close()
        page = open_at(390, address)
        why = {name: page.locator(".tl-card", has=page.get_by_role("heading", name=name, exact=True)).locator(".why").all_inner_texts()
               for name, *_ in rows}
        assert why == {
            "Stuck one": ["A task is stuck: open it to answer"], "Waits on it": ["Waits for: Stuck one"],
            "Asks": ["A blocking question is open"], "Marked by you": ["Waits for you to mark it done"],
            "Loop a": ["Waits in a loop: nothing here can start"], "Loop b": ["Waits in a loop: nothing here can start"]}
        page.close()


def test_the_done_heading_goes_when_there_is_no_room_for_it(open_at):
    page = open_at(390)
    page.get_by_role("button", name="Rows", exact=True).click()
    box(page, "Save a draft").wait_for()
    scroller = page.locator(".tl-box")
    head = page.locator(".tl-head.past")
    scroller.evaluate("(e) => { e.scrollLeft = 0 }")
    head.wait_for(state="visible")
    scroller.evaluate("(e) => { e.scrollLeft = document.querySelector('.tl-now').offsetLeft - 60 }")
    head.wait_for(state="hidden")
    page.close()


def test_a_task_of_the_list_is_tall_enough_to_tap_on_a_phone(open_at):
    page = open_at(390)
    heights = page.locator(".tl-item").evaluate_all("(es) => es.map((e) => e.getBoundingClientRect().height)")
    assert heights and min(heights) >= 44


def test_the_layout_buttons_are_tall_enough_to_tap_on_a_phone(open_at):
    page = open_at(390)
    buttons = page.get_by_role("group", name="Layout").get_by_role("button")
    heights = buttons.evaluate_all("(es) => es.map((e) => e.getBoundingClientRect().height)")
    assert len(heights) == 2 and min(heights) >= 44


# --- A failed background reload keeps the page (queue row R42) ---

VIEW = "**/roadmap/view"
SERVER_MSG = "The database is locked."
FAILED = {"error": {"code": "HTTP_500", "message": SERVER_MSG}}
KEPT = "The roadmap could not be loaded again."
FIRST_LOAD = "Could not load the roadmap."


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    """The roadmap page served once with its app, so a test publishes a live event and the page loads again
    itself. The seed is the default roadmap the other tests in this file see."""
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("roadmap-reload")
    path = tmp / "db.sqlite"
    seed_demo(path, tmp / "repo")
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        seed(path, Path(app.state.runs.data_dir), None)
        yield base, app


def test_a_failed_reload_keeps_the_roadmap_the_chosen_view_and_the_selected_task(browser, live, open_at):
    """One failed background reload must not take the page away: the timeline stays, the chosen view stays
    chosen, the selected task stays selected, and the error says so above. A later good load clears the error."""
    base, app = live
    page = open_at(1280, to=f"{base}/#/p/{DEMO_ID}/roadmap")
    box(page, "Summary page").click()
    page.locator(".tl-selected").get_by_text("Summary page").first.wait_for()
    page.get_by_role("button", name="List", exact=True).click()
    page.get_by_role("button", name="List", pressed=True, exact=True).wait_for()
    # A live event makes the page load again; this load fails on the way (the route answers every later request).
    page.route(VIEW, lambda route: route.fulfill(status=500, json=FAILED))
    with page.expect_response(VIEW) as failed:
        app.state.bus.publish({"kind": "roadmap", "project_id": DEMO_ID})
    failed.value.finished()
    alert = page.get_by_role("alert")
    alert.first.wait_for()
    assert page.get_by_role("heading", name="Answer a ticket").count() > 0, \
        "the failed reload took away the timeline"
    assert page.get_by_role("button", name="List", pressed=True, exact=True).count() == 1, \
        "the failed reload took away the chosen view"
    assert KEPT in alert.first.inner_text(), f"the error does not say the page is kept: {alert.first.inner_text()!r}"
    # The selection is still there: back to rows, the selected task shows its waits again.
    page.get_by_role("button", name="Rows", exact=True).click()
    page.locator(".tl-selected").get_by_text("Summary page").first.wait_for()
    # A later good load clears the error.
    page.unroute(VIEW)
    with page.expect_response(VIEW):
        app.state.bus.publish({"kind": "roadmap", "project_id": DEMO_ID})
    page.get_by_role("alert").wait_for(state="detached")


def test_a_failed_reload_keeps_the_roadmap_on_a_phone(browser, live, open_at):
    """The phone list view is kept through a failed reload too, with the error above it."""
    base, app = live
    page = open_at(390, to=f"{base}/#/p/{DEMO_ID}/roadmap")
    page.get_by_role("heading", name="Answer a ticket").wait_for()
    page.route(VIEW, lambda route: route.fulfill(status=500, json=FAILED))
    with page.expect_response(VIEW) as failed:
        app.state.bus.publish({"kind": "roadmap", "project_id": DEMO_ID})
    failed.value.finished()
    alert = page.get_by_role("alert")
    alert.first.wait_for()
    assert page.get_by_role("heading", name="Answer a ticket").count() > 0, \
        "the failed reload took away the roadmap"
    assert KEPT in alert.first.inner_text(), f"the error does not say the page is kept: {alert.first.inner_text()!r}"


def test_a_first_load_that_fails_shows_the_error(browser, live):
    """With no data yet there is nothing to keep: a first load that fails shows the error as it does today
    (passes on main — it pins the behaviour the row says stays; the fix must not change it)."""
    base, _ = live
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        page.route(VIEW, lambda route: route.fulfill(status=500, json=FAILED))
        page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
        alert = page.get_by_role("alert")
        alert.first.wait_for()
        text = alert.first.inner_text()
        assert FIRST_LOAD in text, f"the first-load error does not say what failed: {text!r}"
        assert SERVER_MSG in text, f"the server's message is not shown: {text!r}"
        assert page.locator(".tl-task").count() == 0, "a failed first load shows a timeline"
    finally:
        close_page(page)


# --- The rows fill the frame when their columns fit; the phone milestone is a thin line ---

ONE_COLUMN = [("One thing to do", [("The whole row", ["Do it"], [("The only task", "q", 1, 0)], [])])]
TWO_COLUMNS = [("Two pieces", [("One row", ["First", "Second"],
               [("The done piece", "w", 1, 0), ("The open piece", "q", 2, 1)], [])])]
EIGHT_COLUMNS = [("Eight columns", [("One row", [f"Step number {n}" for n in range(1, 9)],
                 [(f"Done piece {n}", "w", n, n - 1) for n in range(1, 8)] + [("The open piece", "q", 8, 7)], [])])]

# The frame is what the page can show without scrolling sideways; the rows must fill it when they fit.
FRAME = """() => {
  const sc = document.querySelector('.tl-box')
  const tl = document.querySelector('.tl')
  const line = document.querySelector('.tl-box .tl-line')
  return {
    frame: sc.clientWidth,
    content: tl.getBoundingClientRect().width,
    line: line.getBoundingClientRect().width,
    widths: [...document.querySelectorAll('.tl-task')].map((e) => Math.round(e.getBoundingClientRect().width)),
    scrolls: sc.scrollWidth > sc.clientWidth + 1,
  }
}"""


@pytest.mark.parametrize("width, task_width", [(390, None), (1280, 200)])
def test_one_column_fills_the_frame_and_says_no_step_label(browser, tmp_path, open_at, width, task_width):
    with site(tmp_path, ONE_COLUMN) as address:
        page = open_at(width, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        box(page, "The only task").wait_for()
        # Read the frame only after the observer measured: before that the rows sit at their natural width, and the
        # read fails at random. 5 s is a safety net, its expiry is the failure.
        page.wait_for_function("() => document.querySelector('.tl').getBoundingClientRect().width"
                               " === document.querySelector('.tl-box').clientWidth", timeout=5000)
        got = page.evaluate(FRAME)
        assert not got["scrolls"], f"the frame scrolls with one column: {got}"
        assert got["content"] == got["frame"] and got["line"] == got["frame"], \
            f"the rows do not reach the frame edge: {got}"
        assert got["widths"] == [task_width if width == 1280 else got["frame"] - 24], \
            f"the one column does not take the frame: {got}"
        assert "step" not in box(page, "The only task").inner_text(), \
            "the task covers every step of its row, so the label says nothing"
        page.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_two_columns_share_the_frame_width(browser, tmp_path, open_at, width):
    with site(tmp_path, TWO_COLUMNS) as address:
        page = open_at(width, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        box(page, "The done piece").wait_for()
        # Read the frame only after the observer measured: before that the rows sit at their natural width, and the
        # read fails at random. 5 s is a safety net, its expiry is the failure.
        page.wait_for_function("() => document.querySelector('.tl').getBoundingClientRect().width"
                               " === document.querySelector('.tl-box').clientWidth", timeout=5000)
        got = page.evaluate(FRAME)
        assert not got["scrolls"], f"the frame scrolls with two columns: {got}"
        assert got["content"] == got["frame"] and got["line"] == got["frame"], \
            f"the rows do not reach the frame edge: {got}"
        if width == 1280:
            assert got["widths"] == [200, 200], f"the columns do not grow to the desktop maximum: {got}"
        else:
            assert got["widths"][0] == got["widths"][1] > 112, f"the columns do not share the frame: {got}"
        page.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_more_columns_than_fit_keep_their_fixed_width_and_scroll(browser, tmp_path, open_at, width):
    """Eight columns do not fit on either screen: the tasks keep the fixed width and the frame scrolls sideways.
    (Passes on main — it pins the behaviour the note says stays; the fix must not change it.)"""
    with site(tmp_path, EIGHT_COLUMNS) as address:
        page = open_at(width, address)
        page.get_by_role("button", name="Rows", exact=True).click()
        box(page, "The open piece").wait_for()
        got = page.evaluate(FRAME)
        assert got["scrolls"], f"eight columns fit in the frame; the test seed is wrong: {got}"
        assert got["widths"] == ([112] * 8 if width == 390 else [124] * 8), \
            f"the columns changed width when they do not fit: {got}"
        page.close()


MILESTONE_LINE = """() => {
  const names = document.querySelector('.tl-mile:not(.tl-sizer)')
  const nameBottom = names ? names.getBoundingClientRect().bottom : -1
  return {
    names: names ? names.textContent : '',
    bars: [...document.querySelectorAll('.tl-mbar')].map((e) => {
      const s = getComputedStyle(e)
      const probe = document.createElement('i')
      const state = [...e.classList].find((c) => c.startsWith('s-')) ?? ''
      probe.className = state
      document.body.appendChild(probe)
      probe.style.background = getComputedStyle(probe).borderColor
      const expected = getComputedStyle(probe).backgroundColor
      probe.remove()
      const r = e.getBoundingClientRect()
      return { state, height: parseFloat(s.height), border: parseFloat(s.borderTopWidth),
               filled: expected !== '' && s.backgroundColor === expected,
               empty: e.textContent.trim() === '', below: r.top >= nameBottom }
    }),
  }
}"""


def test_the_phone_milestone_is_a_thin_filled_line_under_its_name(open_at):
    page = open_at(390)
    page.get_by_role("button", name="Rows", exact=True).click()
    box(page, "Save a draft").wait_for()
    # The pinned names follow the scroll, and the scroll only runs once the observer measured: these columns never
    # fit on a phone, so the wait is the scroll landing rather than the frame. 5 s is a safety net, its expiry is the failure.
    page.wait_for_function("() => document.querySelector('.tl-box').scrollLeft > 0", timeout=5000)
    got = page.evaluate(MILESTONE_LINE)
    assert got["bars"], "no milestone bars on the phone"
    assert "Answer from one page" in got["names"], f"the milestone names are not drawn: {got['names']!r}"
    for b in got["bars"]:
        assert 3 <= b["height"] <= 5, f"the milestone is {b['height']} px tall, not a thin line: {b}"
        assert b["border"] == 0, f"the milestone line keeps a border: {b}"
        assert b["state"] != '' and b["filled"], f"the milestone line is not filled with its state colour: {b}"
        assert b["empty"], f"the milestone line still carries text: {b}"
        assert b["below"], f"the milestone line is not under the milestone names: {b}"


@pytest.mark.parametrize("width", [390, 1280])
def test_a_milestone_is_named_without_its_id(open_at, width):
    page = open_at(width)
    page.get_by_role("button", name="Rows", exact=True).click()
    box(page, "Save a draft").wait_for()
    names = page.evaluate("() => [...document.querySelectorAll('.tl-mbar b, .tl-mile:not(.tl-sizer) b')]"
                          ".map((e) => e.textContent)")
    assert names, "no milestone names are drawn"
    stray = [n for n in names if "M1" in n or "M2" in n or "M3" in n]
    assert stray == [], f"a milestone id is drawn in front of the name: {stray}"
