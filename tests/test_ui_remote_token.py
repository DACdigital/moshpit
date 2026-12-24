"""The project page warns about a token in the address of a git remote, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.conftest import run_git
from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

SECRET = "FAKE" + "x" * 20


@pytest.mark.parametrize("width", [390, 1280])
def test_the_warning_shows_without_the_token_and_goes_away_with_it(browser, app_url, tmp_path, width):  # noqa: F811
    base_url, _ = app_url
    run_git(tmp_path / "repo", "config", "remote.origin.url", f"https://user:{SECRET}@forge.invalid/o/r.git")
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        block = page.locator("section[aria-label='Token in a remote address']")
        block.get_by_text("git remote set-url").wait_for()
        assert "--push" in block.inner_text() and ".git/config" in block.inner_text()
        assert SECRET not in page.content()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        run_git(tmp_path / "repo", "config", "remote.origin.url", "git@forge.invalid:o/r.git")
        page.reload()
        page.locator("h1").wait_for()  # the project data has arrived
        block.wait_for(state="detached")
    finally:
        close_page(page)
