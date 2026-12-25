"""The home card of a spec that hit its limit has a button that starts planning.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

CARD = {"kind": "stuck", "title": "moshpit stopped trying", "detail": "The lead sent the spec of R-1 back 3 times.",
        "screen": None, "primary": None, "item": "R-1", "replan": True}


def test_the_button_of_the_card_starts_planning(browser, served):  # noqa: F811
    url, _ = served
    page = browser.new_page()
    try:
        def card(route):
            route.fulfill(json=route.fetch().json() | {"action": CARD})
        page.route(re.compile(rf"/v1/projects/{DEMO_ID}/next$"), card)
        page.route(re.compile(rf"/v1/projects/{DEMO_ID}/planning/start$"),
                   lambda route: route.fulfill(status=201, json={}))
        page.goto(f"{url}/#/p/{DEMO_ID}")
        with page.expect_request("**/planning/start") as sent:
            page.get_by_role("button", name="Start planning").click()
        assert sent.value.method == "POST"
    finally:
        close_page(page)
