"""The new-project wizard when the answer to "Create and start Discovery" never comes, at phone and desktop widths:
the button stops spinning and says the answer did not come, the project opens once it exists for the same folder,
and an "already exists" message links to that project.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import httpx
import pytest

from moshpit.api import create_app
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

NAME = "Invoice reconciler"
SLUG = "invoice-reconciler"
LOST = "The answer did not come"

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


@pytest.fixture
def app(tmp_path):
    """A served app with an empty database. The repo folder is a sibling of the database folder: the database's
    folder is denied for new projects, and the sibling survives the autouse cleanup of `tmp_path`'s neighbours."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    repo = str((tmp_path.parent / f"{tmp_path.name}-invoice-repo").resolve())
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, repo, tmp_path


def fill_wizard(page, repo, message="A reconciler for invoices."):
    page.locator("#w-name").fill(NAME)
    page.locator("#w-repo").fill(repo)
    page.get_by_role("button", name="Next", exact=True).click()
    page.get_by_role("button", name="Next", exact=True).click()
    page.locator("#w-msg").fill(message)


def create_button(page):
    return page.get_by_role("button", name="Create and start Discovery")


def make_project(base, repo):
    """Create the project behind the browser's back, the way a request that already landed would have."""
    r = httpx.post(f"{base}/v1/projects", json={"name": NAME, "repo_path": repo, "create_repo": True,
                                                "project_type": ["generic"]}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_dropped_connection_says_the_answer_did_not_come(browser, app, size):
    """The create request goes out and the connection drops: the button must stop saying "Creating" and say what
    happened instead of spinning forever."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)  # never fulfilled: the answer does not come
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        assert held, "the create request never reached the route"
        page.context.set_offline(True)  # the connection drops while the request waits
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-lost-{size}.png"))
        # the button is usable again: it says what it will do, not that it is still waiting
        create_button(page).wait_for()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_when_the_connection_comes_back_it_opens_the_project_of_the_same_folder(browser, app, size):
    """After the lost answer, the project may well exist (the request landed before the drop). Once the connection
    is back the wizard finds it for the same folder and opens it, without the person pressing anything."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()

    def hold(route):
        if route.request.method == "POST":
            pass  # held: the answer does not come
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        make_project(base, repo)  # the request had landed: the project exists
        page.context.set_offline(False)
        until(lambda: f"/p/{SLUG}/discovery" in page.url, "the project opened after the reconnect",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl", has_text=NAME).wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-reopened-{size}.png"))
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_already_exists_links_to_that_project(browser, app, size):
    """The project exists for the folder (an earlier press landed): the "already exists" message offers a way on —
    a link that opens that project."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="already exists").wait_for()
        link = page.get_by_role("link", name="Open the project")
        link.wait_for()
        link.scroll_into_view_if_needed()  # the message and the link are below the fold on a phone
        page.screenshot(path=str(tmp_path / f"wizard-exists-link-{size}.png"))
        link.click()
        until(lambda: page.url.endswith(f"/p/{SLUG}"), "the project opened from the link",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl", has_text=NAME).wait_for()
    finally:
        close_page(page)
        ctx.close()