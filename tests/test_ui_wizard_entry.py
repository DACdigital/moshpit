"""The wizard's step 1 asks the folder check before it advances: when the typed folder already holds code, instead of
advancing it offers the attached page — "Look at it first" makes the attach row and leads there, "Create the project
anyway" advances as it always did. A folder without code, and a check that errors or is refused, get no offer or show
the refusal as text. At phone and desktop widths.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from moshpit.api import create_app
from tests.conftest import init_repo
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_routes import close_page
from tests.ui_server import serve

NAME = "Invoice desk"
SLUG = "invoice-desk"
OFFER = "This folder already has code"
REFUSED = "a project with this name or folder is already there"

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}

# Screenshots: the tests always run; PNGs are written only when MOSHPIT_SHOTS points at a folder.
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.fixture
def app(tmp_path):
    """A served app with an empty database. The code folder is a git repo with one commit and the plain folder an
    empty dir, both siblings of the database folder: the database's folder is denied for new projects, and the
    siblings survive the autouse cleanup of `tmp_path`'s neighbours."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    code = init_repo(tmp_path.parent / f"{tmp_path.name}-entry-code")
    plain = tmp_path.parent / f"{tmp_path.name}-entry-plain"
    plain.mkdir()
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, code, plain, tmp_path


def open_step1(page, base, folder):
    page.goto(f"{base}/#/new")
    page.locator("#w-name").fill(NAME)
    page.locator("#w-repo").fill(str(folder))


def press_next(page):
    page.get_by_role("button", name="Next", exact=True).click()


@pytest.mark.parametrize("size", list(SIZES))
def test_the_offer_leads_to_the_attached_page(browser, app, size):
    """A folder that holds code: Next offers instead of advancing, and "Look at it first" makes the attach row and
    opens the page for it."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        if SHOTS:
            tag = f"{SIZES[size]['width']}"
            page.screenshot(path=str(Path(SHOTS) / f"wizard-offer-{tag}.png"), full_page=True)
        page.get_by_role("button", name="Look at it first").click()
        page.wait_for_url(re.compile(rf"#/attach/{SLUG}"))
        page.get_by_role("heading", name="Your project").wait_for()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_create_anyway_advances_to_step_two(browser, app, size):
    """"Create the project anyway" advances as the wizard always did, and the offer is gone with the press."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.get_by_role("button", name="Create the project anyway").click()
        page.get_by_role("group", name="Project type").wait_for()
        assert page.get_by_text(OFFER).count() == 0
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_folder_without_code_advances_without_an_offer(browser, app, size):
    """A folder that holds no code: the check answers false, and Next advances as it always did."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, plain)
        press_next(page)
        page.get_by_role("group", name="Project type").wait_for()
        assert page.get_by_text(OFFER).count() == 0
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_folder_that_is_not_there_advances_without_an_offer(browser, app, size):
    """The check errors (a missing folder): no offer, and Next advances as it always did."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code / "not-there")
        press_next(page)
        page.get_by_role("group", name="Project type").wait_for()
        assert page.get_by_text(OFFER).count() == 0
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_the_offer_clears_when_the_folder_changes(browser, app, size):
    """The offer speaks of the folder that was checked: when the folder changes, it is gone — and stays gone when
    the folder changes back, until a new check offers again."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.locator("#w-repo").fill(str(plain))
        expect(page.get_by_text(OFFER)).to_have_count(0)
        page.locator("#w-repo").fill(str(code))
        expect(page.get_by_text(OFFER)).to_have_count(0)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_the_offer_clears_when_the_name_changes(browser, app, size):
    """The offer names the project that would be made of it: when the name changes, it is gone."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.locator("#w-name").fill("Invoice desk, the second one")
        expect(page.get_by_text(OFFER)).to_have_count(0)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_refused_look_shows_its_text_and_keeps_the_offer(browser, app, size):
    """The server refuses the attach row: the refusal shows as text under the offer, and the offer stays so the
    person can press again or choose "anyway"."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()

    def refuse(route):
        if route.request.method == "POST":
            route.fulfill(status=409, content_type="application/json",
                          body=json.dumps({"error": {"code": "PROJECT_EXISTS", "message": REFUSED}}))
        else:
            route.continue_()

    try:
        page.route("**/v1/attach", refuse)
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        expect(page.locator(".note").get_by_role("alert")).to_have_count(0)  # no error text before the refusal
        page.get_by_role("button", name="Look at it first").click()
        page.get_by_role("alert").filter(has_text=REFUSED).wait_for()
        assert page.get_by_text(OFFER).count() == 1
    finally:
        close_page(page)
        ctx.close()