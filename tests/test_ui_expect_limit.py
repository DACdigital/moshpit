"""`expect()` waits as long as every other wait in the tests (tests/waiting.py), not Playwright's own 5 s."""

from tests.test_ui_resume import browser  # noqa: F401  (browser is a fixture)


def test_an_expect_waits_past_playwrights_own_five_seconds(browser):  # noqa: F811
    from playwright.sync_api import expect

    page = browser.new_page()
    try:
        # as late as an answer of a loaded server can be
        page.set_content("<p id=out></p><script>setTimeout(() => { out.textContent = 'loaded' }, 6000)</script>")
        expect(page.locator("#out")).to_have_text("loaded")
    finally:
        page.close()
