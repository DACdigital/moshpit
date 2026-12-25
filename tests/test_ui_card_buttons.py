"""The buttons of a card on the Approvals screen stay where they first show, on a phone and on a desktop. Three answers
that can arrive after the list of approvals make the area above the card taller: the project, the overview (a sandbox
warning) and the usage meter (a stale reading).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from tests.test_ui_merge_result import SIZES, served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page

LATE = {"project": re.compile(rf"/v1/projects/{DEMO_ID}$"), "overview": re.compile(r"/v1/overview$"),
        "meter": re.compile(r"/v1/usage/meter$")}
DRAWN = {"project": "header.top a.chip", "overview": ".sandbox-warn", "meter": ".meter .age.stale"}
BUTTONS = ("Approve", "Reject", "Withdraw")


def _answer(name, route):
    """The server's answer, with what makes the area above the card taller."""
    if name == "meter":
        route.fulfill(json={"seats": [{"seat": "default", "stale": True, "age_s": 4000, "poll_error": "no answer"}]})
    elif name == "overview":
        warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
        route.fulfill(json=route.fetch().json() | {"sandbox": warning})
    else:
        route.continue_()


def _drawn(page):
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("last", LATE)
def test_the_buttons_do_not_move_when_late_data_arrives(browser, served, tmp_path, last, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held = {name: [] for name in LATE}
        for name, pattern in LATE.items():
            page.route(pattern, held[name].append)
        with page.expect_response("**/approvals*") as listed:
            page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        listed.value.finished()
        card = page.locator("article.pass", has_text="Merge task T-2")
        seen = {name: [] for name in BUTTONS}

        def note():
            _drawn(page)
            for name, places in seen.items():
                button = card.get_by_role("button", name=name)
                if button.count():
                    places.append(button.bounding_box())

        note()
        for name in sorted(LATE, key=lambda n: n == last):
            assert held[name], f"the page did not ask for the {name}"
            for route in held[name]:
                _answer(name, route)
            page.unroute(LATE[name])  # a later request goes to the server
            page.locator(DRAWN[name]).wait_for()
            note()
        assert {name: places[1:] for name, places in seen.items()} == {n: p[:-1] for n, p in seen.items()}
        assert all(seen.values())
        card.get_by_role("button", name="Approve").scroll_into_view_if_needed()
        page.screenshot(path=tmp_path / f"card-buttons-{size}.png")
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_the_buttons_show_when_the_late_data_cannot_be_loaded(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        for pattern in LATE.values():
            page.route(pattern, lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{url}/#/p/{DEMO_ID}/approvals")
        page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve").wait_for()
    finally:
        close_page(page)
