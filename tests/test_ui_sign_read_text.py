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


def test_read_and_sign_on_a_phone(browser, base_url, tmp_path):  # noqa: F811
    page = browser.new_page(viewport=SIZES["phone"])
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_role("button", name="Sign it").click()
        page.get_by_role("dialog").get_by_role("button", name="Raise the pass").click()
        page.get_by_role("button", name="Approve").wait_for()
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article.pass", has_text="Sign the brief and architecture")
        card.get_by_role("button", name="Reject").wait_for()
        assert card.get_by_role("button", name="Approve").count() == 0
        card.get_by_role("link", name="Read and sign").click()
        page.locator("article.pass").first.wait_for(state="detached")  # the Approvals page is gone
        approve = page.get_by_role("button", name="Approve")
        approve.wait_for()
        brief = page.get_by_role("tab", name="Brief")
        chat = page.get_by_role("region", name="Discovery chat")
        assert brief.bounding_box()["y"] < chat.bounding_box()["y"]  # on a phone the text to sign comes first

        # another writer changes the text while this page shows the old one: until the person approves, every load of
        # the page gives the old text, so that no load on the way shows the new one first
        api = f"**/v1/projects/{DEMO_ID}/discovery"
        old = page.request.get(f"{base_url}/v1/projects/{DEMO_ID}/discovery").json()

        def approving(route):
            page.unroute(api)
            route.continue_()

        page.route(api, lambda route: route.fulfill(json=old))
        page.route("**/decide", approving)
        conn = db.connect(tmp_path / "m.db")
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        discovery.update_section(conn, None, project, "scope", "Card payments too.", None,
                                 actor_type="human", actor_id="t")
        conn.close()
        approve.click()
        page.get_by_text("The text changed since you opened it. Read it again.").wait_for()
        page.get_by_text("Card payments too.").wait_for()  # the page now shows what is there
        assert page.evaluate("document.documentElement.scrollWidth") <= SIZES["phone"]["width"]
        if shots := os.environ.get("SIGN_SHOTS"):
            page.screenshot(path=Path(shots) / "discovery-sign-390.png", full_page=True)
        approve.click()
        page.get_by_role("region", name="Signed").wait_for()
    finally:
        close_page(page)
