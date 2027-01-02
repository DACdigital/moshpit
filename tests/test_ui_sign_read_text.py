"""The Discovery gate is signed where its text is read: the pass card sends the person there, and the signature covers
the text the page shows.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os
from pathlib import Path

from moshpit import db
from moshpit.flow import discovery
from tests.test_ui_card_buttons import SIZES
from tests.test_ui_sign_checks import base_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page


def change(page, base_url, section, text):
    """Another writer changes a section while the gate is open. Through the server, so the page hears of it."""
    url = f"{base_url}/v1/projects/{DEMO_ID}/discovery/sections/{section}"
    assert page.request.put(url, data={"text": text}).ok


def loaded(page, base_url, name):
    """Wait until the page has loaded what the server holds now. The file's name shows on every tab, and it comes with
    the same answer as the text."""
    url = f"{base_url}/v1/projects/{DEMO_ID}/discovery/material?filename={name}"
    assert page.request.post(url, data="x").ok
    page.get_by_text(f"Material: {name}").wait_for()


def add_estimate(tmp_path):
    conn = db.connect(tmp_path / "m.db")
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
    task = {"id": "E1-T1", "title": "Search", "role": "backend-dev", "hours": 8, "priority": "must",
            "input": "brief", "output": "code"}
    discovery.write_estimate(conn, None, project, {"epics": [{"id": "E1", "title": "MVP", "tasks": [task]}]},
                             actor_type="human", actor_id="t")
    conn.close()


def open_and_raise(browser, base_url):  # noqa: F811
    page = browser.new_page(viewport=SIZES["phone"])
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    page.get_by_role("button", name="Sign it").click()
    page.get_by_role("dialog").get_by_role("button", name="Raise the pass").click()
    page.get_by_role("button", name="Open Architecture first").wait_for()
    return page


def show(page, *tabs):
    for name in tabs:
        page.get_by_role("tab", name=name).click()


def test_read_and_sign_on_a_phone(browser, base_url, tmp_path):  # noqa: F811
    add_estimate(tmp_path)
    page = open_and_raise(browser, base_url)
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article.pass", has_text="Sign the brief, architecture and estimate")
        card.get_by_role("button", name="Ask for changes").wait_for()
        assert card.get_by_role("button", name="Approve").count() == 0
        card.get_by_role("link", name="Read and sign").click()
        page.locator("article.pass").first.wait_for(state="detached")  # the Approvals page is gone
        # both documents and the estimate were on the screen before the pass can be approved
        assert page.get_by_role("button", name="Open Architecture first").is_disabled()
        if shots := os.environ.get("SIGN_SHOTS"):
            page.screenshot(path=Path(shots) / "discovery-sign-390-unread.png", full_page=True)
        brief = page.get_by_role("tab", name="Brief")
        chat = page.get_by_role("region", name="Discovery chat")
        assert brief.bounding_box()["y"] < chat.bounding_box()["y"]  # on a phone the text to sign comes first
        show(page, "Architecture")
        assert page.get_by_role("button", name="Open Estimate first").is_disabled()
        show(page, "Estimate", "Brief")
        approve = page.get_by_role("button", name="Approve")
        approve.wait_for()

        change(page, base_url, "scope", "Card payments too.")
        page.get_by_text("Card payments too.").wait_for()  # the page loads the new text by itself
        approve.click()
        page.get_by_text("The text changed since you opened it. Read it again.").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth") <= SIZES["phone"]["width"]
        if shots := os.environ.get("SIGN_SHOTS"):
            page.screenshot(path=Path(shots) / "discovery-sign-390.png", full_page=True)
        approve.click()  # read again: the brief is on the screen
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)


def test_a_changed_tab_is_opened_again_before_the_next_try(browser, base_url, tmp_path):  # noqa: F811
    page = open_and_raise(browser, base_url)
    try:
        show(page, "Architecture", "Brief")
        change(page, base_url, "risks", "A new risk.")
        page.get_by_role("button", name="Approve").click()
        page.get_by_text("The text changed since you opened it. Read it again.").wait_for()
        assert page.get_by_role("button", name="Open Architecture first").is_disabled()
        show(page, "Architecture")
        page.get_by_text("A new risk.").wait_for()
        page.get_by_role("button", name="Approve").click()
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)


def test_no_second_try_before_the_refused_page_has_loaded_again(browser, base_url):  # noqa: F811
    """A refusal shows before the page has loaded the text again: a press there would send the refused text once more."""
    page = open_and_raise(browser, base_url)
    try:
        show(page, "Architecture", "Brief")
        url = f"**/v1/projects/{DEMO_ID}/discovery"
        held = []
        change(page, base_url, "scope", "Card payments too.")
        page.get_by_text("Card payments too.").wait_for()
        page.route(url, held.append)
        approve = page.get_by_role("button", name="Approve")
        approve.click()
        page.get_by_text("The text changed since you opened it. Read it again.").wait_for()
        assert approve.is_disabled()
        for route in held:
            route.continue_()
        page.unroute(url)
        approve.click()  # waits until the button is ready again
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)


def test_a_persons_own_save_does_not_refuse_their_signature(browser, base_url):  # noqa: F811
    page = open_and_raise(browser, base_url)
    try:
        show(page, "Architecture", "Brief")
        page.locator(".sec", has_text="Scope").first.get_by_role("button", name="Edit").click()
        page.get_by_role("textbox", name="Edit Scope").fill("My own scope.")
        page.get_by_role("button", name="Save", exact=True).click()
        page.get_by_role("textbox", name="Edit Scope").wait_for(state="detached")  # saved
        page.get_by_role("button", name="Approve").click()
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)


def test_a_tab_that_showed_another_text_than_the_signed_one_is_refused(browser, base_url):  # noqa: F811
    page = open_and_raise(browser, base_url)
    try:
        sections = page.request.get(f"{base_url}/v1/projects/{DEMO_ID}/discovery").json()["architecture"]["sections"]
        before = next(s["text"] for s in sections if s["section"] == "risks")
        change(page, base_url, "risks", "A risk that is gone again.")
        loaded(page, base_url, "first.txt")
        show(page, "Architecture")
        page.get_by_text("A risk that is gone again.").wait_for()  # this is what the person saw
        show(page, "Brief")
        change(page, base_url, "risks", before)
        page.get_by_role("button", name="Approve").click()
        page.get_by_text("The text changed since you opened it. Read it again.").wait_for()
        assert page.get_by_role("button", name="Open Architecture first").is_disabled()
    finally:
        close_page(page)


def test_a_tab_first_opened_after_a_change_is_signed_as_shown(browser, base_url):  # noqa: F811
    page = open_and_raise(browser, base_url)
    try:
        change(page, base_url, "risks", "Written after the page was opened.")
        loaded(page, base_url, "later.txt")
        show(page, "Architecture")
        page.get_by_text("Written after the page was opened.").wait_for()
        page.get_by_role("button", name="Approve").click()
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)
