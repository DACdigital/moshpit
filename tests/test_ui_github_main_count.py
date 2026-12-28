"""The project page: the commits that are not on GitHub, and the button that looks at GitHub's main now.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page
from tests.waiting import WAIT_S

BLOCK = "section[aria-label=\"GitHub's main\"]"
TEXTS = {None: "has not seen GitHub's main yet", 0: "has no commits that are not on GitHub",
         1: "has 1 commit that is not on GitHub", 12: "has 12 commits that are not on GitHub"}


def open_page(browser, base_url, width, github_main):  # noqa: F811
    """The page of the demo project, with `github_main` in the answer of /next."""
    page = browser.new_page(viewport={"width": width, "height": 900})

    def answer(route):
        r = route.fetch()
        route.fulfill(response=r, body=json.dumps(r.json() | {"github_main": github_main}))
    page.route("**/next", answer)
    page.goto(f"{base_url}/#/p/{DEMO_ID}")
    page.get_by_role("heading").first.wait_for()
    return page


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("ahead", TEXTS)
def test_the_page_says_how_many_commits_are_not_on_github(browser, app_url, width, ahead):  # noqa: F811
    page = open_page(browser, app_url[0], width, {"ahead": ahead})
    try:
        page.locator(BLOCK).get_by_text(TEXTS[ahead]).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)


RESULTS = {
    "taken": (200, {"outcome": "taken", "code": "OK", "text": ""}, "The project has what is new on GitHub"),
    "same": (200, {"outcome": "same", "code": "SAME", "text": ""}, "Nothing new on GitHub"),
    "refused": (200, {"outcome": "refused", "code": "CONFLICT", "text": "both changed README.md"}, "both changed README.md"),
    "stopped": (409, {"error": {"code": "START_STOPPED", "message": "the project is stopped or paused"}}, "stopped or paused"),
}


@pytest.mark.parametrize(("status", "body", "says"), RESULTS.values(), ids=RESULTS)
def test_the_button_looks_once_and_says_what_came_of_it(browser, app_url, status, body, says):  # noqa: F811
    page, calls, waiting = open_page(browser, app_url[0], 390, {"ahead": 2}), [], []
    try:
        page.route("**/github-main/look", lambda route: (calls.append(route.request.method), waiting.append(route)))
        block = page.locator(BLOCK)
        button = block.get_by_role("button", name="Look at GitHub now")
        with page.expect_request("**/github-main/look"):
            button.click()
        block.locator("button:disabled").wait_for()  # a look can take a while: no second one
        waiting[0].fulfill(status=status, json=body)
        block.get_by_text(says).wait_for()
        assert calls == ["POST"] and button.is_enabled()
    finally:
        close_page(page)


def test_a_count_that_failed_is_not_called_a_missing_look(browser, app_url):  # noqa: F811
    page = open_page(browser, app_url[0], 390, {"ahead": None, "looked": True})
    try:
        page.locator(BLOCK).get_by_text("could not count the commits that are not on GitHub").wait_for()
    finally:
        close_page(page)


def test_an_open_page_shows_the_count_of_a_look_that_moshpit_started(browser, app_url):  # noqa: F811
    page, now = browser.new_page(viewport={"width": 390, "height": 900}), {"ahead": None, "looked": False}
    events, asked = [], []

    def second(response):  # the page asks twice when it opens, and then only after an event
        if response.url.endswith("/next"):
            asked.append(response)
        return len(asked) == 2

    def answer(route):
        r = route.fetch()
        route.fulfill(response=r, body=json.dumps(r.json() | {"github_main": now}))
    page.route("**/next", answer)
    page.route("**/events*", events.append)  # held until the look is over
    try:
        with page.expect_response(second), page.expect_request("**/events*"):
            page.goto(f"{app_url[0]}/#/p/{DEMO_ID}")
        page.locator(BLOCK).get_by_text(TEXTS[None]).wait_for()
        now = {"ahead": 12, "looked": True}
        for route in events:
            route.fulfill(content_type="text/event-stream", body='event: push\ndata: {"kind": "push"}\n\n')
        page.locator(BLOCK).get_by_text(TEXTS[12]).wait_for(timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
    finally:
        close_page(page)


def test_on_another_computer_the_button_is_off_and_says_why(browser, app_url):  # noqa: F811
    """The page as a phone opens it: by an address in the home network. The server would refuse the button there."""
    there, here = "http://192.0.2.7", app_url[0]
    page = browser.new_page(viewport={"width": 390, "height": 900})

    def answer(route):
        if "/events" in route.request.url:
            return route.abort()
        r = route.fetch(url=route.request.url.replace(there, here), headers={"origin": here})  # the server wants both to agree
        if route.request.url.endswith("/next"):
            return route.fulfill(response=r, body=json.dumps(r.json() | {"github_main": {"ahead": 2, "looked": True}}))
        return route.fulfill(response=r)
    page.route("**/*", answer)
    try:
        page.goto(f"{there}/#/p/{DEMO_ID}")
        block = page.locator(BLOCK)
        block.get_by_text("Only on the computer that runs moshpit").wait_for()
        assert block.get_by_role("button", name="Look at GitHub now").is_disabled()
        assert TEXTS[12].replace("12", "2") in block.inner_text()
    finally:
        close_page(page)


def test_a_project_that_is_not_on_github_shows_nothing(browser, app_url):  # noqa: F811
    page = open_page(browser, app_url[0], 1280, None)
    try:
        assert page.locator(BLOCK).count() == 0
    finally:
        close_page(page)
