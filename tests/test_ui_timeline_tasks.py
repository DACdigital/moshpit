"""The Tasks level of the roadmap timeline in a browser: the list.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
# Before the imports: with no built UI the whole file skips, on a source that does not have these pages too.
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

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
        seed(path, Path(app.state.runs.data_dir), phases, tmp_path / "repo")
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


def test_a_functionality_with_tasks_has_no_move_buttons(open_at):
    page = open_at(1280)
    assert page.get_by_role("button", name="Move ").count() == 0


@pytest.mark.parametrize("width", [1280, 390])
def test_a_functionality_without_tasks_is_moved_with_an_optional_reason(browser, tmp_path, open_at, width):  # noqa: F811
    rows = [("Has a task", ["Do it"], [("Its task", "q", 1, 0)], []), ("Export", ["Do it"], [], []), ("Import", ["Do it"], [], [])]
    done = [("Sign in", ["Sign in"], [("Accounts", "w", 1, 0)], [])]
    with site(tmp_path, [("Early work", done), ("Later work", rows)]) as address:
        page = open_at(width, address, "Export")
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
