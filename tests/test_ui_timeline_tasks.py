"""The Tasks level of the roadmap timeline in a browser: the list, the rows, the selected task and the drawn waits.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from tests.tasks_seed import seed, stress  # noqa: E402
from tests.test_ui_time import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo  # noqa: E402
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
        seed(path, Path(app.state.runs.data_dir), phases, tmp_path / "repo")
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


def test_the_page_says_where_the_order_of_the_tasks_is_changed(open_at):
    page = open_at(390)
    link = page.get_by_role("link", name="Change what comes next in Order")
    assert link.get_attribute("href").endswith("/roadmap/order")


def test_a_functionality_with_tasks_has_no_move_buttons(open_at):
    page = open_at(1280)
    assert page.get_by_role("button", name="Move ").count() == 0


@pytest.mark.parametrize("width", [1280, 390])
def test_a_functionality_without_tasks_is_moved_with_an_optional_reason(browser, tmp_path, open_at, width):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], []), ("Import", ["Do it"], [], [])]
    done = [("Sign in", ["Sign in"], [("Accounts", "w", 1, 0)], [])]
    with site(tmp_path, [("Early work", done), ("Later work", rows)]) as address:
        page = listed(open_at(width, address))
        page.get_by_role("button", name="Show 1 functionality").click()
        assert page.get_by_role("button", name="Move Has a task up").count() == 0
        assert page.get_by_role("button", name="Move Import down").is_disabled()
        for name, reason in (("Import", ""), ("Export", "Users ask for it")):
            page.get_by_role("button", name=f"Move {name} up").click()
            page.get_by_label(f"Why move {name}? (optional)").fill(reason)
            page.get_by_role("button", name="Record and move").click()
            page.get_by_role("status").filter(has_text="Recorded as").wait_for()
            page.wait_for_function("(n) => [...document.querySelectorAll('.tl-card h3')].map((h) => h.textContent)[2] === n", arg=name)
            assert page.get_by_role("heading", name="Sign in", level=3).is_visible()  # what was open stays open
        assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        page.close()


def test_the_rows_list_what_has_no_tasks_with_its_move_buttons(browser, tmp_path, open_at):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], [])]
    with site(tmp_path, [("Later work", rows)]) as address:
        page = open_at(1280, address)
        section = page.get_by_role("region", name="Without tasks yet")
        section.get_by_role("button", name="Move Export up").click()
        section.get_by_role("button", name="Record and move").click()
        page.get_by_role("status").filter(has_text="Recorded as").wait_for()
        page.close()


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


def test_a_row_without_tasks_says_so(browser, tmp_path, open_at):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], [])]
    with site(tmp_path, [("Later work", rows)]) as address:
        page = open_at(1280, address)
        page.locator(".tl-names .tl-name", has_text="Export").get_by_text("no tasks yet").wait_for()
        page.close()
