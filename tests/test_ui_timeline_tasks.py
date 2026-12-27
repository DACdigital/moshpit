"""The Tasks level of the roadmap timeline in a browser: the list.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from moshpit import db  # noqa: E402
from tests.tasks_seed import seed  # noqa: E402
from tests.test_ui_time import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo  # noqa: E402
from tests.ui_server import serve  # noqa: E402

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

    def go(width, to=url, first="Answer a ticket"):
        page = browser.new_page(viewport={"width": width, "height": 800})
        pages.append(page)
        page.goto(to)
        page.get_by_role("heading", name=first).wait_for()
        return page

    yield go
    for p in pages:
        p.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_the_list_names_each_step_and_the_state_of_its_tasks(open_at, width):
    page = open_at(width)
    page.get_by_role("heading", name="1. Write an answer").wait_for()
    card = page.locator(".tl-card", has_text="Answer a ticket").first
    assert "being built" in card.locator(".tl-item", has_text="Save a draft").inner_text()
    assert card.locator(".tl-item", has_text="Save a draft").get_attribute("href").endswith("/outcomes?task=T-111")
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")


@pytest.mark.parametrize("width", [1280, 390])
def test_a_done_milestone_keeps_its_functionalities_closed_until_asked(open_at, width):
    page = open_at(width)
    button = page.get_by_role("button", name="Show 4 functionalities")
    button.wait_for()
    assert page.get_by_text("Spam filter", exact=True).count() == 0
    button.click()
    page.get_by_text("Spam filter", exact=True).wait_for()
    page.get_by_role("button", name="Hide 4 functionalities").click()
    page.get_by_text("Spam filter", exact=True).wait_for(state="detached")


def test_the_page_says_where_the_order_of_the_tasks_is_changed(open_at):
    page = open_at(390)
    link = page.get_by_role("link", name="Change what comes next in Order")
    assert link.get_attribute("href").endswith("/roadmap/order")


def test_no_functionality_has_move_buttons_and_one_without_tasks_says_so(browser, tmp_path, open_at):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], [])]
    with site(tmp_path, [("Later work", rows)]) as address:
        page = open_at(390, address, "Export")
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
        page = open_at(390, address, "Stuck one")
        why = {name: page.locator(".tl-card", has=page.get_by_role("heading", name=name, exact=True)).locator(".why").all_inner_texts()
               for name, *_ in rows}
        assert why == {
            "Stuck one": ["A task is stuck: open it to answer"], "Waits on it": ["Waits for: Stuck one"],
            "Asks": ["A blocking question is open"], "Marked by you": ["Waits for you to mark it done"],
            "Loop a": ["Waits in a loop: nothing here can start"], "Loop b": ["Waits in a loop: nothing here can start"]}
        page.close()


def test_a_task_of_the_list_is_tall_enough_to_tap_on_a_phone(open_at):
    page = open_at(390)
    heights = page.locator(".tl-item").evaluate_all("(es) => es.map((e) => e.getBoundingClientRect().height)")
    assert heights and min(heights) >= 44
