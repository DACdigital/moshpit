"""PO inbox in a real browser: a question or proposal whose decision could not be saved says so on its decided
card, and the collapsed "Decided" section is open so the warning is seen. The commit fails for real: a pre-commit
hook that refuses it.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.decide_failures import refuse_commit_of
from tests.test_ui_inbox import DEMO_ID, P_CARD, Q_CARD, browser, loaded, serve  # noqa: F401 (fixtures)
from tests.ui_routes import close_page

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

WARNING = "the decision was not saved: git "  # then which git call failed


@pytest.mark.parametrize("width", [390, 1280])
def test_a_decision_that_was_not_saved_is_shown_on_the_card(serve, browser, width):
    base, path, _ = serve()
    refuse_commit_of(path.parent / "repo", ".moshpit/decisions.md")
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/inbox")
        loaded(page)
        card = page.locator(Q_CARD)
        card.get_by_role("textbox", name="Your answer").fill("Yes")
        card.get_by_role("button", name="Answer").click()
        card.get_by_role("alert").wait_for()  # visible: the section it moved to is open
        assert card.get_by_role("alert").inner_text().startswith(f"answered, but {WARNING}")
        card = page.locator(P_CARD)
        card.get_by_role("button", name="Reject").click()
        page.get_by_role("dialog").get_by_role("textbox").fill("Not now")
        page.get_by_role("dialog").get_by_role("button", name="Reject").click()
        card.get_by_role("alert").wait_for()
        assert card.get_by_role("alert").inner_text().startswith(f"rejected, but {WARNING}")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.reload()  # it comes from the approval, so it is still there
        page.locator(Q_CARD).get_by_role("alert").wait_for()
    finally:
        close_page(page)
