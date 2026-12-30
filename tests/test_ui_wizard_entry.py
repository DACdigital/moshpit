"""The wizard's step 1 asks the folder check before it advances: when the typed folder already holds code, instead of
advancing it offers the attached page — "Look at it first" opens the page of the row that waits for the folder, or
makes the row and leads there, "Create the project anyway" advances as it always did. A folder without code, and a
check that errors or is refused, get no offer or show the refusal as text. While a look runs the offer is off, a
late check answer that follows a changed folder does nothing, and Next waits for one of the two offers to be picked.
At phone and desktop widths.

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
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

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
        expect(page.get_by_role("button", name="Next", exact=True)).to_be_disabled()  # the offer is picked, not passed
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


@pytest.mark.parametrize("size", list(SIZES))
def test_a_waiting_row_is_reopened_with_its_saved_note(browser, app, size):
    """Look at the folder, leave the page, and come back through New project with the same folder: the offer opens
    the page of the row that waits instead of refusing a second row for the folder, and the saved note is there."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.get_by_role("button", name="Look at it first").click()
        page.wait_for_url(re.compile(rf"#/attach/{SLUG}"))
        box = page.get_by_label("What do you want next?")
        box.wait_for()  # the card is there only once the look arrived
        box.fill("customers should pay by card")
        page.get_by_role("button", name="Save note").click()
        page.get_by_text("Note saved").wait_for()
        page.goto(f"{base}/#/")  # leave the attached page for home
        page.get_by_role("main").get_by_role("link", name="New project", exact=True).click()  # the sidebar has one too
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.get_by_role("button", name="Look at it first").click()
        page.wait_for_url(re.compile(rf"#/attach/{SLUG}"))
        expect(box).to_have_value("customers should pay by card")
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f"wizard-reopened-{SIZES[size]['width']}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_look_in_flight_disables_the_offer_and_ignores_a_second_press(browser, app, size):
    """"Look at it first" while the server takes its time: the button says it is looking and stays disabled, "anyway",
    the name, the folder and the folder button are off, a second press sends no second request, and the refusal that
    ends the wait shows its text and brings the offer back."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held = []

    def hold_post(route):
        if route.request.method == "POST":
            held.append(route)  # the answer stays pending until the test sends it
        else:
            route.continue_()

    try:
        page.route("**/v1/attach", hold_post)
        open_step1(page, base, code)
        press_next(page)
        page.get_by_text(OFFER).wait_for()
        page.get_by_role("button", name="Look at it first").click()
        until(lambda: held, "the attach row is on its way", pump=pump(page))
        looking = page.get_by_role("button", name=re.compile("^Looking"))
        expect(looking).to_have_count(1)  # the button says what it is doing now
        expect(page.get_by_role("button", name="Look at it first")).to_have_count(0)
        expect(looking).to_be_disabled()
        expect(page.get_by_role("button", name="Create the project anyway")).to_be_disabled()
        expect(page.locator("#w-name")).to_be_disabled()
        expect(page.locator("#w-repo")).to_be_disabled()
        expect(page.get_by_role("button", name=re.compile("Choose folder"))).to_be_disabled()
        if SHOTS:
            page.screenshot(path=str(Path(SHOTS) / f"wizard-looking-{SIZES[size]['width']}.png"), full_page=True)
        looking.click(force=True)  # a second press while it looks sends nothing
        assert len(held) == 1
        held[0].fulfill(status=409, content_type="application/json",  # the folder was taken while the look ran
                        body=json.dumps({"error": {"code": "PROJECT_EXISTS", "message": REFUSED}}))
        page.get_by_role("alert").filter(has_text=REFUSED).wait_for()  # the refusal shows as text
        expect(looking).to_have_count(0)  # the wait ended: the button is what it was
        expect(page.get_by_role("button", name="Look at it first")).to_be_enabled()
        expect(page.locator("#w-repo")).to_be_enabled()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_check_that_answers_after_the_folder_changed_does_nothing(browser, app, size):
    """Next checks the folder as it was typed: when the folder changes before the check answers, the late answer does
    not move the wizard to a folder that was not checked — a new press checks the folder as it is now."""
    base, code, plain, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held = []
    try:
        page.route("**/v1/check-folder*", lambda route: held.append(route))  # the answer stays pending until the test sends it
        open_step1(page, base, code)
        press_next(page)
        until(lambda: held, "the check is on its way", pump=pump(page))
        page.locator("#w-repo").fill(str(plain))  # the folder changes while the check runs; the fields stay live
        held[0].fulfill(status=200, content_type="application/json", body=json.dumps({"holds_code": False}))
        expect(page.get_by_role("group", name="Project type")).to_have_count(0)  # still step 1: the late answer did nothing
        expect(page.get_by_text(OFFER)).to_have_count(0)
        press_next(page)  # a new press checks the folder as it is now: plain, no code
        until(lambda: len(held) == 2, "the second check is on its way", pump=pump(page))
        held[1].fulfill(status=200, content_type="application/json", body=json.dumps({"holds_code": False}))
        page.get_by_role("group", name="Project type").wait_for()  # step 2
    finally:
        close_page(page)
        ctx.close()