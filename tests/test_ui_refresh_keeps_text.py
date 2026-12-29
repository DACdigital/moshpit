"""A failed background reload keeps the list and what is typed in it: the error shows above the list instead of
replacing it, and a first load that fails shows the error alone as before. Both guarded screens, phone and desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.test_ui_questions import BATCH, LIST_URL, browser, loaded, serve  # noqa: F401  (the harness lives there)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page, pump
from tests.waiting import until

HEADS = {
    "questions": "Could not load the open questions.",
    "approvals": "Could not load approvals.",
}
DOWN = "The server failed."


def fail_list(route):
    """The list endpoint is down: every request the page makes for it fails with a server error."""
    route.fulfill(
        status=500,
        headers={"content-type": "application/json"},
        body='{"error": {"code": "HTTP_500", "message": "The server failed."}}',
    )


def add_answer_card(path):
    """An open stuck gate without a question text: on the Approvals screen it is a card with an answer box, not a
    link to the questions list."""
    conn = db.connect(path)
    try:
        agent = conn.execute(
            "SELECT id FROM agent WHERE project_id = ? AND role_id = 'backend-dev' LIMIT 1",
            (DEMO_ID,),
        ).fetchone()["id"]
        approvals.raise_gate(
            conn,
            EventBus(),
            DEMO_ID,
            "stuck",
            "Run the migration now",
            role="backend-dev",
            agent_id=agent,
            payload={},
        )
    finally:
        conn.close()


def add_list_card(path):
    """One gate that carries a questions list: a single card with its own answer boxes."""
    conn = db.connect(path)
    try:
        approvals.raise_gate(conn, EventBus(), DEMO_ID, "stuck", "Some questions", role="backend-dev",
                             payload={"questions": [{"text": "Which colour?", "options": []}]})
    finally:
        conn.close()


def open_screen(page, base_url, screen):
    page.goto(f"{base_url}/#/p/{DEMO_ID}/{screen}")
    loaded(page)


def keep_typed_text(page, base_url, made, screen):
    """A project event brings a reload and the reload fails: the list and the typed text stay, the error is above
    them. Before the fix the Guard replaced the whole list with the error and the text was gone."""
    if screen == "approvals":
        card = page.locator(
            "article.pass"
        ).first  # the open gate, above the decided ones
    else:
        card = page.locator("article.pass").nth(
            1
        )  # Q-2, typed into while the other two wait
    box = card.get_by_role("textbox")
    box.fill("half an answer")
    page.route(LIST_URL, fail_list)
    out = page.request.post(
        f"{base_url}/v1/projects/{DEMO_ID}/approvals/{made[0]['id']}/decide",
        data={"outcome": "answer", "answer": "SQLite"},
    )
    assert out.ok, (
        out.text()
    )  # the event that ticks the page: another question decided through the API
    alert = page.get_by_role("alert")
    alert.wait_for()
    assert HEADS[screen] in alert.inner_text() and DOWN in alert.inner_text()
    cards = page.locator("article.pass")
    assert (
        cards.count() >= 1
    )  # before the fix the error replaced the list: no card is left
    if screen == "questions":
        assert [c.get_attribute("aria-label").split(":")[0] for c in cards.all()] == [
            "Q-1",
            "Q-2",
            "Q-3",
        ]
    else:
        assert "Run the migration now" in cards.first.inner_text()
    assert box.input_value() == "half an answer"  # what was typed is still there


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
@pytest.mark.parametrize("screen", ["questions", "approvals"])
def test_a_failed_reload_keeps_the_list_and_the_typed_text(
    browser, serve, screen, width
):
    base_url, path, made = serve(BATCH)
    if screen == "approvals":
        add_answer_card(path)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        open_screen(page, base_url, screen)
        keep_typed_text(page, base_url, made, screen)
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
@pytest.mark.parametrize("screen", ["questions", "approvals"])
def test_a_first_load_that_fails_shows_the_error(browser, serve, screen, width):
    base_url, _, _ = serve(BATCH)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.route(LIST_URL, fail_list)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/{screen}")
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert HEADS[screen] in alert.inner_text() and DOWN in alert.inner_text()
        assert (
            page.locator("article.pass").count() == 0
        )  # nothing to keep: the error stands alone
    finally:
        close_page(page)


OLD = "This is the list from before. It may be out of date."


def card_for(page, screen):
    return page.locator("article.pass").nth(0 if screen == "approvals" else 1)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
@pytest.mark.parametrize("screen", ["questions", "question list", "approvals"])
def test_an_answered_card_on_a_kept_list_says_sent_and_takes_nothing_more(browser, serve, screen, width):
    base_url, path, _ = serve([] if screen == "question list" else BATCH)
    if screen == "question list":
        add_list_card(path)
    if screen == "approvals":
        add_answer_card(path)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        open_screen(page, base_url, "questions" if screen == "question list" else screen)
        card = page.locator("article.pass").first if screen == "question list" else card_for(page, screen)
        card.get_by_role("textbox").fill("yes")
        assert page.get_by_text(OLD).count() == 0
        failed = []
        page.route(LIST_URL, lambda route: (fail_list(route), failed.append(route)))
        card.get_by_role("button", name="Answer", exact=True).click()
        page.get_by_text(OLD).wait_for()
        card.get_by_text("Sent.", exact=True).wait_for()
        for name in ["Answer", "Reject"] + (["Withdraw"] if screen == "approvals" else []):
            assert card.get_by_role("button", name=name, exact=True).is_disabled(), name
        # The call reloads, and so does its event 250 ms later: a late one that succeeds takes "Try again" away.
        until(lambda: len(failed) >= 2, "both reloads of the answer failed", pump=pump(page))
        page.unroute(LIST_URL)
        page.get_by_role("button", name="Try again").click()
        page.get_by_text(OLD).wait_for(state="detached")
        assert page.get_by_role("alert").count() == 0  # a good reload takes the error away
    finally:
        close_page(page)


@pytest.mark.parametrize("screen", ["questions", "approvals"])
def test_a_card_that_is_still_open_after_a_good_reload_can_be_answered_again(browser, serve, screen):
    base_url, path, _ = serve(BATCH)
    if screen == "approvals":
        add_answer_card(path)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        open_screen(page, base_url, screen)
        card = card_for(page, screen)
        card.get_by_role("textbox").fill("yes")
        page.route("**/decide", lambda route: route.fulfill(status=200, json={}))  # taken, and nothing changes
        with page.expect_response(LIST_URL):
            card.get_by_role("button", name="Answer", exact=True).click()
        if screen == "approvals":
            card.get_by_text("Sent.", exact=True).wait_for(state="detached")
            assert card.get_by_role("button", name="Answer", exact=True).is_enabled()
        else:  # a question card stays shut: its answer is taken
            assert card.get_by_role("button", name="Answer", exact=True).is_disabled()
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_a_refusal_says_the_list_is_refreshed_only_after_a_good_reload(browser, serve, width):
    base_url, _, made = serve(BATCH)
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        open_screen(page, base_url, "questions")
        card = card_for(page, "questions")
        card.get_by_role("textbox").fill("yes")
        page.route(LIST_URL, fail_list)
        out = page.request.post(
            f"{base_url}/v1/projects/{DEMO_ID}/approvals/{made[1]['id']}/decide",
            data={"outcome": "answer", "answer": "SQLite"},
        )
        assert out.ok, out.text()
        page.get_by_text(OLD).wait_for()
        card.get_by_role("button", name="Answer", exact=True).click()
        refusal = page.get_by_role("alert").filter(has_text="not open")
        refusal.wait_for()
        assert "refreshed" not in refusal.inner_text()
        page.unroute(LIST_URL)
        page.get_by_role("button", name="Try again").click()
        refusal.filter(has_text="The list is refreshed.").wait_for()
        page.route(LIST_URL, fail_list)
        out = page.request.post(
            f"{base_url}/v1/projects/{DEMO_ID}/approvals/{made[2]['id']}/decide",
            data={"outcome": "answer", "answer": "yes"},
        )
        assert out.ok, out.text()
        page.get_by_text(OLD).wait_for()
        assert "refreshed" not in refusal.inner_text()  # not beside "Could not load"
        page.unroute(LIST_URL)
        page.route("**/v1/projects/other/approvals*", lambda r: r.fulfill(json={"items": [], "crew_answered": 0}))
        page.goto(f"{base_url}/#/p/other/questions")
        page.get_by_text("No open questions").wait_for()
        assert page.get_by_text("not open").count() == 0  # the refusal stays with its project
        page.goto(f"{base_url}/#/p/{DEMO_ID}/questions")
        page.get_by_text("Which database should we use?").wait_for()
        assert page.get_by_text("not open").count() == 0  # and does not come back with it
    finally:
        close_page(page)


def test_a_refusal_does_not_claim_a_refresh_that_is_still_on_its_way(browser, serve):
    base_url, _, _ = serve(BATCH)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    held = []
    try:
        open_screen(page, base_url, "questions")
        card = card_for(page, "questions")
        card.get_by_role("textbox").fill("yes")
        refused = {"error": {"code": "NOT_OPEN", "message": "approval is answered, not open"}}
        page.route("**/decide", lambda r: r.fulfill(status=409, json=refused))
        page.route(LIST_URL, held.append)
        card.get_by_role("button", name="Answer", exact=True).click()
        refusal = page.get_by_role("alert").filter(has_text="not open")
        refusal.wait_for()
        assert "refreshed" not in refusal.inner_text()
        page.unroute(LIST_URL)
        held[0].continue_()
        refusal.filter(has_text="The list is refreshed.").wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("kind", ["question", "question list", "pass"])
def test_a_call_that_fails_leaves_the_card_usable(browser, serve, kind):
    base_url, path, _ = serve([] if kind == "question list" else BATCH)
    if kind == "question list":
        add_list_card(path)
    if kind == "pass":
        add_answer_card(path)
    page = browser.new_page(viewport={"width": 390, "height": 900})
    try:
        open_screen(page, base_url, "approvals" if kind == "pass" else "questions")
        card = page.locator("article.pass").first
        card.get_by_role("textbox").fill("yes")
        failed = {"error": {"code": "HTTP_500", "message": "The server failed."}}
        page.route("**/decide", lambda r: r.fulfill(status=500, json=failed))
        with page.expect_response(LIST_URL):  # the screen reloads after every call
            card.get_by_role("button", name="Answer", exact=True).click()
        page.get_by_role("alert").filter(has_text=DOWN).wait_for()
        for name in ["Answer", "Reject"]:
            assert card.get_by_role("button", name=name, exact=True).is_enabled(), name
        assert page.get_by_text("Sent.", exact=True).count() == 0
    finally:
        close_page(page)
