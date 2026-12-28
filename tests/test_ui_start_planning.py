"""The button of the "Your move" card does the thing where the card says so: it starts the planner, sends ready tasks,
syncs the project or asks for a draft spec's approval. A real server and browser, fake SDK. Skipped when playwright, a
browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import asyncio
import json
import socket
import threading

import pytest

from tests.command_store import set_command
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_stuck_review import _task
from tests.test_ui_resume import DESKTOP, DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_routes import close_page, pump
from tests.waiting import until


@pytest.fixture
def base(served):
    return served[0]


@pytest.fixture
def served(tmp_path, repo, monkeypatch):
    """The server's address, its environment and its app."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    e = Env(tmp_path, repo, monkeypatch)
    set_command(e.conn, "test", "true")
    e.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    e.conn.commit()

    async def behavior(client, text):
        yield init_msg()
        await asyncio.Event().wait()  # the planner stays at work

    e.sdk.behavior = behavior
    app = create_app(e.db_path, ui_dist=DIST)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, True  # no real Claude behind the app
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    until(lambda: srv.started, "the test server started", observe=lambda: f"started={srv.started}")
    yield f"http://127.0.0.1:{port}", e, app
    srv.should_exit = True
    t.join(timeout=5)
    e.close()


def open_home(browser, base, viewport=DESKTOP):  # noqa: F811
    page = browser.new_page(viewport=viewport)
    page.goto(f"{base}/#/p/demo")
    return page


def move(page):
    return page.get_by_role("region", name="Your move")


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_start_planning_starts_the_planner_from_the_home_page(browser, base, viewport):  # noqa: F811
    page = open_home(browser, base, viewport)
    held = []
    page.route("**/planning/start", held.append)
    button = move(page).get_by_role("button", name="Start planning")
    button.wait_for()
    assert move(page).get_by_role("textbox").count() == 0  # the first plan is made from the brief: nothing to ask
    button.click()
    until(lambda: held, "the start was asked", pump=pump(page))
    assert button.is_disabled()
    held[0].continue_()
    move(page).get_by_text("1 agent is on it").wait_for()
    assert button.count() == 0
    close_page(page)


ASKED = "What do you want planned?"


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_failed_planner_run_is_said_on_the_home_page(browser, served, viewport):  # noqa: F811
    base, e, _app = served

    async def planner(client, text):
        yield init_msg()
        raise RuntimeError("the planner fell over")

    e.sdk.behavior = planner
    page = open_home(browser, base, viewport)
    move(page).get_by_role("button", name="Start planning").click()
    until(lambda: e.q("SELECT 1 AS one FROM run r JOIN agent a ON a.id = r.agent_id"
                      " WHERE r.project_id = 'demo' AND a.role_id = 'planner' AND r.status = 'failed'"),
          "the planner run failed", pump=pump(page))
    move(page).get_by_text("Planning failed").wait_for()  # the card says the run failed, and its button starts it again
    assert move(page).get_by_role("button", name="Start planning").is_enabled()
    close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_failed_start_is_said_on_the_card_and_keeps_what_was_typed(browser, base, viewport):  # noqa: F811
    page = open_home(browser, base, viewport)
    page.route("**/planning/start", lambda r: r.fulfill(status=201, json={
        "id": "planner.1", "status": "failed", "exit_reason": "auth"}))
    next_with(page, "plan_more")
    box = move(page).get_by_role("textbox", name=ASKED)
    box.fill("Add CSV export")
    move(page).get_by_role("button", name="Do it").click()
    said = move(page).get_by_role("alert").locator("div")
    said.wait_for()
    assert said.inner_text() == "The planner did not start: the seat login failed"  # the code the run left, in words
    assert box.input_value() == "Add CSV export"  # nothing was sent: the words stay for another try
    assert move(page).get_by_role("button", name="Do it").is_enabled()
    close_page(page)


def test_a_long_word_wraps_instead_of_scrolling_the_phone_page(browser, base):  # noqa: F811
    page = open_home(browser, base, PHONE)
    next_with(page, "plan", detail="abcd." * 40)  # one word of 200 letters: it wraps, or the page scrolls sideways
    move(page).get_by_text("abcd.abcd").wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_plan_more_work_asks_what_is_wanted_and_gives_it_to_the_planner(browser, served, viewport):  # noqa: F811
    base, e, _app = served
    _task(e.conn, "done")  # a finished plan: home says "Built"
    e.conn.commit()
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    page = open_home(browser, base, viewport)
    box = move(page).get_by_role("textbox", name=ASKED)
    button = move(page).get_by_role("button", name="Plan more work")
    button.click()  # all is built: the box opens on a press
    box.wait_for()
    title = move(page).get_by_role("heading").bounding_box()
    assert title["x"] - move(page).bounding_box()["x"] < 120  # the button does not widen the icon's column
    assert button.is_disabled()
    if viewport == DESKTOP:  # the box has the card's whole width, not one column of it
        assert box.bounding_box()["width"] > 0.9 * move(page).bounding_box()["width"]
    box.fill("   ")
    assert button.is_disabled()
    box.fill("Add CSV export to the report page")
    button.click()
    until(lambda: prompts, "the planner got its prompt", pump=pump(page))
    assert "Add CSV export to the report page" in prompts[0]
    move(page).get_by_text("1 agent is on it").wait_for()
    close_page(page)


def test_a_refused_plan_of_more_work_keeps_what_was_typed(browser, base):  # noqa: F811
    page = open_home(browser, base)
    page.route("**/planning/start", lambda r: r.fulfill(
        status=409, content_type="application/json",
        body=json.dumps({"error": {"code": "NO_PLANNER", "message": "no planner can start now"}})))
    next_with(page, "plan_more")
    box = move(page).get_by_role("textbox", name=ASKED)
    box.fill("Add CSV export")
    move(page).get_by_role("button", name="Do it").click()
    move(page).get_by_text("no planner can start now").wait_for()
    assert box.input_value() == "Add CSV export"
    close_page(page)


def test_the_box_takes_no_more_than_the_server_does_and_is_empty_after_a_start(browser, base):  # noqa: F811
    page = open_home(browser, base)
    page.route("**/planning/start", lambda r: r.fulfill(status=201, json={}))
    next_with(page, "plan_more")  # the card stays, so the box is still there after the start
    box = move(page).get_by_role("textbox", name=ASKED)
    box.fill("x" * 8001)
    assert len(box.input_value()) == 8000
    move(page).get_by_role("button", name="Do it").click()
    until(lambda: box.input_value() == "", "the box was emptied", pump=pump(page))
    close_page(page)


def test_the_box_takes_no_typing_while_the_planner_is_started(browser, base):  # noqa: F811
    page = open_home(browser, base)
    held = []
    page.route("**/planning/start", held.append)
    next_with(page, "plan_more")
    box = move(page).get_by_role("textbox", name=ASKED)
    box.fill("Add CSV export")
    move(page).get_by_role("button", name="Do it").click()
    until(lambda: held, "the start was asked", pump=pump(page))
    assert box.is_disabled()  # what is typed now would be thrown away with the sent text
    held[0].fulfill(status=201, json={})
    until(box.is_enabled, "the box takes text again", pump=pump(page))
    close_page(page)


def test_typed_text_stays_with_its_project(browser, served):  # noqa: F811
    base, e, _app = served
    e.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at)"
                   " VALUES ('other', 'u-other', 'Other', '/nowhere', '2026-01-01T00:00:00Z')")
    e.conn.commit()
    page = open_home(browser, base)
    next_with(page, "plan_more")
    box = move(page).get_by_role("textbox", name=ASKED)
    box.fill("Add CSV export")
    page.goto(f"{base}/#/p/other")
    page.get_by_role("heading", name="Other").wait_for()
    box.wait_for()
    assert box.input_value() == ""  # one project's words never reach another one's planner
    page.goto(f"{base}/#/p/demo")
    page.get_by_role("heading", name="Demo").wait_for()
    box.wait_for()
    assert box.input_value() == "Add CSV export"
    close_page(page)


def test_a_refused_start_is_shown_on_the_card(browser, base):  # noqa: F811
    page = open_home(browser, base)
    page.route("**/planning/start", lambda r: r.fulfill(
        status=409, content_type="application/json",
        body=json.dumps({"error": {"code": "NO_PLANNER", "message": "no planner can start now"}})))
    button = move(page).get_by_role("button", name="Start planning")
    button.click()
    move(page).get_by_text("no planner can start now").wait_for()
    assert button.is_enabled() and move(page).get_by_role("link", name="See what it asks").count() == 0
    close_page(page)


def test_the_give_up_card_links_to_what_the_planner_asks(browser, base):  # noqa: F811
    page = open_home(browser, base)
    page.route("**/planning/start", lambda r: r.fulfill(
        status=409, content_type="application/json",
        body=json.dumps({"error": {"code": "PLANNER_ASKS_PO", "message": "the planner waits for an answer"}})))

    def stuck(route):
        body = route.fetch().json()
        body["action"] = {"kind": "stuck", "title": "moshpit stopped trying", "screen": None, "replan": True}
        route.fulfill(json=body)
    page.route("**/next", stuck)
    page.reload()
    page.get_by_role("region", name="Start planning again").get_by_role("button", name="Start planning").click()
    page.get_by_text("the planner waits for an answer").wait_for()
    page.get_by_role("link", name="See what it asks").click()
    page.wait_for_url("**/#/p/demo/inbox")
    close_page(page)


def next_with(page, do, until_=lambda: False, **action):
    """The home card as `do` would draw it, until `until_` is true: from then on the server's own."""
    def answer(route):
        if until_():
            return route.continue_()
        body = route.fetch().json()
        body["action"] = {"kind": "idle", "title": "T", "screen": None, "primary": "Do it", "do": do, **action}
        route.fulfill(json=body)
    page.route("**/next", answer)
    page.reload()



QUESTION = "Do sums round up or down?"


@pytest.mark.parametrize("tool,heading", [("ask_po", "inbox"), ("ask", "approvals")], ids=["moshpit_ask_po", "moshpit_ask"])
def test_a_planner_that_waits_for_an_answer_is_linked_from_the_card(browser, served, tool, heading):  # noqa: F811
    base, e, app = served
    app.state.runs.ask_wait_s = 0.05  # nobody answers in time: the turn ends with the question open

    async def planner(client, text):
        tools = client.options.mcp_servers["moshpit"]["tools"]
        yield init_msg()
        if tool == "ask_po":
            await tools.ask_po(QUESTION, "The spec does not say.", ["up", "down"], "up", True, "what")
        else:
            await tools.ask(QUESTION, ["up", "down"], "up", "what")
        yield result_msg()

    e.sdk.behavior = planner
    page = open_home(browser, base)
    move(page).get_by_role("button", name="Start planning").click()
    until(lambda: any(not run.turn_active and (run.po_wait or run.asks) for run in list(app.state.runs.live.values())),
          "the planner asked and ended its turn", pump=pump(page))
    next_with(page, "plan")  # the card with the button, over a real planner that waits
    move(page).get_by_role("button", name="Do it").click()
    move(page).get_by_text("the planner waits for an answer").wait_for()
    move(page).get_by_role("link", name="See what it asks").click()
    page.wait_for_url(f"**/#/p/demo/{heading}")
    if tool == "ask":  # Approvals lists a person's questions as one line that leads to them
        page.get_by_role("link", name="1 agent question waits for your answer in Open questions").click()
    page.get_by_text(QUESTION).first.wait_for()
    close_page(page)

@pytest.mark.parametrize("do,path,reply,said", [
    ("dispatch", "/build/dispatch", {"started": [], "waiting": [{"task_id": "T-1", "code": "NO_AGENT", "reason": "no free agent"}]},
     "No task started. T-1: no free agent"),
    ("sync", "/sync", {}, "The project was synced."),
], ids=["dispatch", "sync"])
def test_the_other_buttons_call_their_route_and_say_what_came_of_it(browser, base, do, path, reply, said):  # noqa: F811
    page = open_home(browser, base)
    asked = []
    page.route(f"**/demo{path}", lambda r: (asked.append(r.request.method), r.fulfill(json=reply)))
    next_with(page, do)
    move(page).get_by_role("button", name="Do it").click()
    move(page).get_by_text(said).wait_for()
    assert asked == ["POST"]
    close_page(page)


def test_a_draft_spec_is_asked_for_before_the_review_page_opens(browser, base):  # noqa: F811
    page = open_home(browser, base)
    asked = []
    page.route("**/specs/R-1/ask", lambda r: (asked.append(r.request.method),
                                              r.fulfill(status=201, json={"outcome": "pending"})))
    next_with(page, "spec_gate", screen="spec-review", item="R-1")
    move(page).get_by_role("button", name="Do it").click()
    page.wait_for_url("**/#/p/demo/spec-review")
    assert asked == ["POST"]
    close_page(page)


@pytest.mark.parametrize("outcome,said", [("approved", "approved the spec of R-1 without a reader"),
                                          ("denied", "denies spec approvals")])
def test_a_spec_rule_that_opens_no_approval_is_said_on_the_card(browser, base, outcome, said):  # noqa: F811
    page = open_home(browser, base)
    asked = []
    page.route("**/specs/R-1/ask", lambda r: (asked.append(True), r.fulfill(status=201, json={"outcome": outcome})))
    # after the answer the card is another one: the words must outlive it
    next_with(page, "spec_gate", until_=lambda: bool(asked), screen="spec-review", item="R-1")
    move(page).get_by_role("button", name="Do it").click()
    move(page).get_by_text(said).wait_for()
    assert page.url.endswith("#/p/demo")
    close_page(page)


def test_a_card_can_offer_the_planner_next_to_its_own_button(browser, base):  # noqa: F811
    page = open_home(browser, base, PHONE)
    started = []
    page.route("**/planning/start", lambda r: (started.append(r.request.method), r.fulfill(status=201, json={})))
    next_with(page, "sync", also={"do": "plan", "primary": "Start planning"})
    move(page).get_by_role("button", name="Do it").wait_for()
    move(page).get_by_role("button", name="Start planning").click()
    until(lambda: started, "the planner was asked", pump=pump(page))
    close_page(page)


@pytest.mark.parametrize("do,answer,stays", [("dispatch", {"started": [], "waiting": [
    {"task_id": "T-1", "code": "AGENT_BUSY", "reason": "all agents are busy"}]}, False),
    ("sync", {}, True)], ids=["dispatch", "sync"])
def test_the_words_of_a_button_do_not_stay_under_a_later_card(browser, base, do, answer, stays):  # noqa: F811
    page = open_home(browser, base)
    card = {"title": "first"}
    asked = []

    def draw(route):
        body = route.fetch().json()
        body["action"] = {"kind": "idle" if asked else do, "title": card["title"], "screen": None,
                          "primary": "Do it", "do": do}
        route.fulfill(json=body)

    def did(route):
        asked.append(True)
        card["title"] = "second"
        route.fulfill(json=answer)

    page.route("**/next", draw)
    page.route("**/build/dispatch" if do == "dispatch" else "**/demo/sync", did)
    page.reload()
    said = move(page).get_by_role("status")
    move(page).get_by_role("button", name="Do it").click()
    move(page).get_by_role("heading", name="second").wait_for()
    assert said.count() == (1 if stays else 0)  # what was done is read under the card that came of it
    card["title"] = "third"  # a change that nothing on the page asked for: the words are not about that card
    page.get_by_role("button", name="Kill the amps").click()  # a reload of the project that is not the card's
    page.get_by_role("button", name="Stop all runs").click()
    move(page).get_by_role("heading", name="third").wait_for()
    said.wait_for(state="detached")
    close_page(page)


def test_a_second_button_is_under_the_first_on_a_wide_screen(browser, base):  # noqa: F811
    page = open_home(browser, base)
    next_with(page, "sync", also={"do": "plan", "primary": "Start planning"})
    first = move(page).get_by_role("button", name="Do it")
    first.wait_for()
    one, two = first.bounding_box(), move(page).get_by_role("button", name="Start planning").bounding_box()
    assert abs((one["x"] + one["width"]) - (two["x"] + two["width"])) < 2 and two["y"] > one["y"]
    close_page(page)
