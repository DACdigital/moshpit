"""The new-project wizard's "Max agents at once" field when the person wants a number of their own: the field can
be emptied while editing and stays empty, Next is off until the field holds a whole number from 1 to 200, and
typing 5 into the emptied field gives 5 — not the default number with a 5 stuck on the end. Creating the project
then carries the number the field holds.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from moshpit.api import create_app
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_routes import close_page
from tests.ui_server import serve

NAME = "Five agents"
SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


@pytest.fixture
def app(tmp_path):
    """A served app with an empty database. The repo folder is a sibling of the database folder: the database's
    folder is denied for new projects, and the sibling survives the autouse cleanup of `tmp_path`'s neighbours."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    repo = str((tmp_path.parent / f"{tmp_path.name}-agents-repo").resolve())
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, repo, tmp_path


def step_two(page, repo):
    """The wizard's step 2, where the agents field lives: the name and repo filled on step 1, Next pressed.
    Returns the agents field and the Next button of this step."""
    page.locator("#w-name").fill(NAME)
    page.locator("#w-repo").fill(repo)
    page.get_by_role("button", name="Next", exact=True).click()
    field = page.locator("#w-agents")
    field.wait_for()
    return field, page.get_by_role("button", name="Next", exact=True)


@pytest.mark.parametrize("size", list(SIZES))
def test_the_agents_field_can_be_emptied_and_retyped(browser, app, size):
    """The field starts at the server's default. Emptying it (select all, delete) leaves it empty while the person
    types, and Next is off until the field holds 1-200: empty, 0 and 250 keep it off, and typing 5 into the
    emptied field gives 5 and brings Next back."""
    base, repo, _ = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        field, next_button = step_two(page, repo)
        assert field.input_value() != "", "the field starts at the default, not empty"
        field.fill("")  # select all, delete: the person wants to type their own number
        assert field.input_value() == "", "the emptied field stays empty while editing"
        assert next_button.is_disabled(), "Next is off while the field is empty"
        field.fill("0")
        assert next_button.is_disabled(), "Next is off while the field holds 0"
        field.fill("250")
        assert next_button.is_disabled(), "Next is off while the field holds 250"
        field.fill("")
        page.keyboard.type("5")
        assert field.input_value() == "5", "typing 5 into the emptied field gives 5"
        assert next_button.is_enabled(), "Next comes back once the field holds a number in 1-200"
    finally:
        close_page(page)
        ctx.close()


def test_creating_with_five_creates_the_project_with_five(browser, app):
    """The number the field holds is the number the project is created with: empty the field, type 5, press
    Create — the request carries 5 and the wizard lands on the new project."""
    base, repo, _ = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    sent = []

    def record(route):
        if route.request.method == "POST":
            sent.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    try:
        page.route("**/v1/projects", record)
        page.goto(f"{base}/#/new")
        field, next_button = step_two(page, repo)
        field.fill("")
        page.keyboard.type("5")
        assert field.input_value() == "5"
        next_button.click()  # step 3: no message typed, so the button says "Create project"
        page.get_by_role("button", name="Create project").wait_for()
        page.get_by_role("button", name="Create project").click()
        page.wait_for_url(lambda url: "/p/" in url)
        assert sent and sent[-1].get("max_parallel_agents") == 5, sent
    finally:
        close_page(page)
        ctx.close()
