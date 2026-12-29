"""Milestones kept for later on the roadmap page: a card each after the planned work, and the form that keeps one.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
from pathlib import Path

import pytest

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
if not (DIST / "index.html").exists():
    pytest.skip("ui/dist is not built (cd ui && npm run build)", allow_module_level=True)

from tests.test_task_order_move import PLAN, planned  # noqa: E402,F401  (fixture)
from tests.test_ui_next_actor import browser  # noqa: E402,F401  (the browser fixture)
from tests.ui_routes import close_page  # noqa: E402
from tests.ui_server import serve  # noqa: E402
from tests.waiting import until  # noqa: E402

GOAL = "The desk understands a German ticket."
FEATURES = "Translation next to the ticket\nAnswer in the language of the customer"


@pytest.fixture
def site(planned):  # noqa: F811
    from moshpit.api import create_app

    with planned.c.app.state.flow.conn() as c:
        path = c.execute("PRAGMA database_list").fetchone()["file"]
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield planned, f"{base}/#/p/demo/roadmap"


@pytest.fixture
def page(browser):  # noqa: F811
    p = browser.new_page()
    yield p
    close_page(p)  # the page loads again on live events: a route handler can be in flight here


def keep(f, name, **more):
    r = f.c.post("/v1/projects/demo/roadmap/future", json={"name": name, "goal": GOAL, **more})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def change(f, statement):
    with f.c.app.state.flow.conn() as c:
        c.execute(statement)
        c.commit()


def names(f):
    return [m["name"] for m in f.c.get("/v1/projects/demo/roadmap/view").json()["phases"] if m["future"]]


def button(scope, name):
    return scope.get_by_role("button", name=name, exact=True)


def card(page, title):
    return page.get_by_role("article", name=title)


def test_a_person_keeps_a_milestone_for_later(site, page):
    f, url = site
    page.goto(url)
    button(page, "Add a milestone").click()
    dialog = page.get_by_role("dialog", name="What do you want next?")
    assert button(dialog, "Keep for later").is_disabled()
    dialog.get_by_label("Name").fill("German customers")
    dialog.get_by_label("What should be better then?").fill(GOAL)
    dialog.get_by_label("Rough features, one per line").fill(f"  {FEATURES}\n\n")
    button(dialog, "Keep for later").click()
    dialog.wait_for(state="detached")
    later = page.get_by_role("region", name="Not planned yet")
    kept = card(later, "M3 German customers")
    for text in ("Later", "Only a sketch", GOAL, *FEATURES.split("\n")):
        kept.get_by_text(text, exact=True).wait_for()
    assert kept.get_by_role("progressbar").count() == 0
    button(page, "List").click()  # a wide page starts with the rows
    page.get_by_role("region", name=re.compile(": Polish$")).wait_for()
    assert page.get_by_role("region", name=re.compile(": German customers$")).count() == 0  # the timeline draws planned work only
    page.reload()
    card(page, "M3 German customers").wait_for()


def test_the_first_one_is_next_when_no_planned_milestone_is(site, page):
    f, url = site
    change(f, "UPDATE task SET status = 'done'")
    keep(f, "Search")
    keep(f, "Numbers")
    page.goto(url)
    card(page, "M3 Search").get_by_text("Next", exact=True).wait_for()
    card(page, "M4 Numbers").get_by_text("Later", exact=True).wait_for()


def test_a_person_changes_and_removes_a_kept_milestone(site, page):
    f, url = site
    keep(f, "Search", features=["By word"])
    page.goto(url)
    button(card(page, "M3 Search"), "Edit").click()
    dialog = page.get_by_role("dialog", name="Change M3")
    assert dialog.get_by_label("Rough features, one per line").input_value() == "By word"
    dialog.get_by_label("Name").fill("Find old tickets")
    button(dialog, "Save").click()
    dialog.wait_for(state="detached")
    button(card(page, "M3 Find old tickets"), "Edit").click()
    dialog = page.get_by_role("dialog", name="Change M3")
    button(dialog, "Remove").click()
    ask = page.get_by_role("dialog", name="Remove M3?")
    button(ask, "Remove").click()
    card(page, "M3 Find old tickets").wait_for(state="detached")
    assert names(f) == []


def test_too_many_features_are_said_and_nothing_is_lost(site, page):
    f, url = site
    page.goto(url)
    button(page, "Add a milestone").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Name").fill("Much")
    dialog.get_by_label("What should be better then?").fill(GOAL)
    box = dialog.get_by_label("Rough features, one per line")
    for text in ("\n".join(f"f{n}" for n in range(11)), "x" * 201):
        box.fill(text)
        dialog.get_by_role("alert").get_by_text("At most 10 features, 200 characters each.").wait_for()
        assert button(dialog, "Keep for later").is_disabled()
    box.fill("one")
    assert button(dialog, "Keep for later").is_enabled()


def test_a_refused_change_is_said_in_the_form(site, page):
    f, url = site
    keep(f, "Search")
    page.goto(url)
    button(card(page, "M3 Search"), "Edit").click()
    dialog = page.get_by_role("dialog", name="Change M3")
    dialog.get_by_label("Name").fill("Find")
    assert f.c.delete("/v1/projects/demo/roadmap/future/M3").status_code == 200
    button(dialog, "Save").click()
    dialog.get_by_role("alert").get_by_text("no milestone M3").wait_for()
    assert dialog.get_by_label("Name").input_value() == "Find"


def test_typing_stays_in_its_field_while_the_page_loads_again(site, page):
    f, url = site
    page.goto(url)
    button(page, "Add a milestone").click()
    goal = page.get_by_role("dialog").get_by_label("What should be better then?")
    goal.click()
    page.keyboard.type("half ")
    # Added through the served app, not the test client, so the page hears of it and loads again.
    page.evaluate("(goal) => fetch('/v1/projects/demo/roadmap/future', {method: 'POST', headers: {'Content-Type':"
                  " 'application/json'}, body: JSON.stringify({name: 'From elsewhere', goal})})", GOAL)
    card(page, "M3 From elsewhere").wait_for()
    page.keyboard.type("done")
    assert goal.input_value() == "half done"


def test_kept_milestones_move_among_themselves(site, page):
    f, url = site
    keep(f, "Search")
    keep(f, "Numbers")
    change(f, "UPDATE milestone SET position = -1 WHERE id = 'M3'")  # as when a plan adds a milestone after a kept one
    page.goto(url)
    assert button(page, "Move Search up").is_disabled()
    assert button(page, "Move Proof up").count() == 0  # planned work is moved in Order
    button(page, "Move Numbers up").click()
    page.get_by_label("Why move Numbers? This is recorded as a decision.").fill("sooner")
    button(page, "Record and move").click()
    page.get_by_role("status").get_by_text("Recorded as").wait_for()
    page.wait_for_function("() => [...document.querySelectorAll('article h2')].map((e) => e.textContent)"
                           ".join('|') === 'M4 Numbers|M3 Search'")
    assert names(f) == ["Numbers", "Search"]


def test_no_milestone_is_added_outside_build(site, page):
    f, url = site
    keep(f, "Search")

    def in_design(route):
        answer = route.fetch()
        route.fulfill(response=answer, json={**answer.json(), "current_phase": "design"})

    page.route("**/v1/projects/demo", in_design)
    page.goto(url)
    card(page, "M3 Search").wait_for()
    assert button(page, "Add a milestone").count() == 0


@pytest.mark.parametrize("width", [390, 1280])
def test_the_cards_fit_the_width(site, page, width):
    f, url = site
    for name in ("Search", "Numbers", "German customers"):
        keep(f, name, features=["a" * 200])
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url)
    card(page, "M5 German customers").wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    for name in ("Add a milestone", "Edit"):
        assert page.get_by_role("button", name=name, exact=True).first.bounding_box()["height"] >= 44


def test_remove_stands_apart_at_the_left(site, page):
    f, url = site
    keep(f, "Search")
    for width in (390, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(url)
        button(card(page, "M3 Search"), "Edit").click()
        dialog = page.get_by_role("dialog", name="Change M3")
        field, remove, cancel = (x.bounding_box() for x in (dialog.get_by_label("Name"), button(dialog, "Remove"),
                                                              button(dialog, "Cancel")))
        assert abs(remove["x"] - field["x"]) < 2
        assert cancel["x"] - (remove["x"] + remove["width"]) >= 24
        button(dialog, "Cancel").click()


def all_built(f, url, page, answer, sent):
    """A kept card on a page that offers Plan more work, and a planner start that answers `answer`."""
    keep(f, "Search", features=["By word", "By customer"])
    change(f, "UPDATE task SET status = 'done'")

    def start(route):
        sent.append(route.request.post_data_json)
        route.fulfill(status=answer[0], json=answer[1])

    page.route("**/planning/start", start)
    page.goto(url)
    button(card(page, "M3 Search"), "Plan this now").click()
    return page.get_by_role("dialog", name="Plan M3 now")


def test_plan_this_now_sends_the_edited_text_and_the_card_stays(site, page):
    f, url = site
    sent = []
    dialog = all_built(f, url, page, (201, {"id": "A-1.1", "status": "running"}), sent)
    box = dialog.get_by_label("What do you want planned?")
    assert box.input_value() == f"Search\n{GOAL}\n- By word\n- By customer"
    box.fill("Search, by word only")
    button(dialog, "Plan more work").click()
    page.get_by_role("status").get_by_text("The planner started on Search. Its card stays here until").wait_for()
    assert sent == [{"note": "Search, by word only", "milestone": "M3"}]
    card(page, "M3 Search").wait_for()


@pytest.fixture
def with_planner(planned):  # noqa: F811
    """The page on a server whose planner is the fake one of the flow tests."""
    from moshpit.api import create_app

    with planned.c.app.state.flow.conn() as c:
        path = c.execute("PRAGMA database_list").fetchone()["file"]
    app = create_app(path, ui_dist=DIST)
    app.state.runs.adapter, app.state.runs.auth_check = planned.c.app.state.runs.adapter, True
    planned.c.portal.call(planned.c.app.state.runs.stop_role, "demo", "planner")
    with serve(app) as base:
        yield planned, f"{base}/#/p/demo/roadmap"


def test_plan_this_now_fills_the_card_after_a_run_that_failed(with_planner, page):
    f, url = with_planner
    keep(f, "Search", features=["By word"])
    change(f, "UPDATE task SET status = 'done'")
    ran = []

    async def fails(client, text, tools):
        ran.append(text)
        raise RuntimeError("the model is gone")

    async def writes(client, text, tools):
        item = {"id": "R-9", "title": "By word", "spec": "1. A word finds it.",
                "tasks": [{"title": "search", "owns": ["search.py"]}]}
        await tools.plan_write({"milestones": PLAN["milestones"] + [{"id": "M3", "name": "Search", "items": [item]}]})

    f.script.on["planner"] = fails
    page.goto(url)

    def ask():
        button(card(page, "M3 Search"), "Plan this now").click()
        button(page.get_by_role("dialog", name="Plan M3 now"), "Plan more work").click()

    ask()
    page.get_by_role("status").get_by_text("The planner started on Search.").wait_for()
    until(lambda: ran, "the planner ran")
    card(page, "M3 Search").get_by_text("By word", exact=True).wait_for()  # still kept, with its text
    f.script.on["planner"] = writes
    ask()  # offered again once the failed run is over
    card(page, "M3 Search").wait_for(state="detached")
    assert names(f) == []
    view = f.c.get("/v1/projects/demo/roadmap/view").json()["phases"]
    assert [(p["id"], p["name"], [i["id"] for i in p["items"]]) for p in view][-1] == ("M3", "Search", ["R-9"])
    assert len(view) == 4


@pytest.mark.parametrize("answer, said", [
    ((409, {"error": {"code": "AGENT_BUSY", "message": "a planner is already at work"}}), "a planner is already at work"),
    ((201, {"id": "A-1.1", "status": "failed", "exit_reason": "no seat"}), "The planner did not start: no seat"),
    ((201, {"id": "A-1.1", "status": "running", "state": "queued"}), "The planner is queued"),  # as get_run says it
], ids=["refused", "failed", "queued"])
def test_the_card_stays_when_planning_did_not_start(site, page, answer, said):
    f, url = site
    dialog = all_built(f, url, page, answer, [])
    button(dialog, "Plan more work").click()
    page.get_by_text(said).wait_for()
    card(page, "M3 Search").wait_for()
    assert names(f) == ["Search"]


@pytest.mark.parametrize("code, said", [("auth", "The planner did not start: the seat login failed"),
                                        ("start", "The planner did not start"),
                                        (None, "The planner did not start: see Runs")],
                     ids=["auth-code", "start-code", "no-code"])
def test_a_failed_start_says_its_code_in_words(site, page, code, said):
    f, url = site
    dialog = all_built(f, url, page, (201, {"id": "A-1.1", "status": "failed", "exit_reason": code}), [])
    button(dialog, "Plan more work").click()
    err = dialog.get_by_role("alert").locator("div")
    err.wait_for()
    assert err.inner_text() == said  # the code the run left is said in words; nothing of it shows through
    card(page, "M3 Search").wait_for()
    assert names(f) == ["Search"]


def test_plan_this_now_waits_for_the_offer_to_plan_more(site, page):
    f, url = site
    keep(f, "Search")  # the plan's tasks are still open
    page.goto(url)
    button(card(page, "M3 Search"), "Edit").wait_for()
    assert button(page, "Plan this now").count() == 0


def hold(page, pattern, method):
    """Requests of this method wait in the returned list until the test answers them."""
    held = []
    page.route(pattern, lambda route: held.append(route) if route.request.method == method else route.fallback())
    return held


def refusal(route, code="BUSY", message="not now"):
    route.fulfill(status=409, json={"error": {"code": code, "message": message}})


def open_form(page):
    button(page, "Add a milestone").click()
    dialog = page.get_by_role("dialog", name="What do you want next?")
    dialog.get_by_label("Name").fill("Much")
    dialog.get_by_label("What should be better then?").fill(GOAL)
    return dialog


def test_a_name_and_a_goal_are_both_needed(site, page):
    f, url = site
    page.goto(url)
    dialog = open_form(page)
    for label in ("Name", "What should be better then?"):
        field = dialog.get_by_label(label)
        was = field.input_value()
        field.fill("  ")
        assert button(dialog, "Keep for later").is_disabled(), label
        field.fill(was)
        assert button(dialog, "Keep for later").is_enabled(), label


def test_a_field_takes_no_more_than_the_server_does(site, page):
    f, url = site
    dialog = all_built(f, url, page, (201, {"id": "A-1.1"}), [])
    note = dialog.get_by_label("What do you want planned?")
    note.fill("x" * 8001)
    assert len(note.input_value()) == 8000
    button(dialog, "Cancel").click()
    button(page, "Add a milestone").click()
    dialog = page.get_by_role("dialog", name="What do you want next?")
    for label, most in (("Name", 80), ("What should be better then?", 500)):
        dialog.get_by_label(label).fill("x" * (most + 1))
        assert len(dialog.get_by_label(label).input_value()) == most, label


def test_no_milestone_is_added_before_there_is_a_plan(site, page):
    f, url = site
    keep(f, "Search")

    def no_items(route):
        answer = route.fetch()
        view = answer.json()
        route.fulfill(response=answer, json={**view, "phases": [{**p, "items": []} for p in view["phases"]]})

    page.route("**/roadmap/view", no_items)
    page.goto(url)
    card(page, "M3 Search").wait_for()
    page.get_by_text("Only a sketch").wait_for()
    assert button(page, "Add a milestone").count() == 0


def start_keep(f, url, page):
    held = hold(page, "**/roadmap/future", "POST")
    page.goto(url)
    dialog = open_form(page)
    button(dialog, "Keep for later").click()
    return dialog, "Keep for later", held


def start_save(f, url, page):
    keep(f, "Search")
    held = hold(page, "**/roadmap/future/M3", "PUT")
    page.goto(url)
    button(card(page, "M3 Search"), "Edit").click()
    dialog = page.get_by_role("dialog", name="Change M3")
    button(dialog, "Save").click()
    return dialog, "Save", held


def start_remove(f, url, page):
    keep(f, "Search")
    held = hold(page, "**/roadmap/future/M3", "DELETE")
    page.goto(url)
    button(card(page, "M3 Search"), "Edit").click()
    dialog = page.get_by_role("dialog", name="Change M3")
    button(dialog, "Remove").click()
    button(page.get_by_role("dialog", name="Remove M3?"), "Remove").click()
    return dialog, "Save", held


def start_plan(f, url, page):
    keep(f, "Search")
    change(f, "UPDATE task SET status = 'done'")
    held = hold(page, "**/planning/start", "POST")
    page.goto(url)
    button(card(page, "M3 Search"), "Plan this now").click()
    dialog = page.get_by_role("dialog", name="Plan M3 now")
    button(dialog, "Plan more work").click()
    return dialog, "Plan more work", held


@pytest.mark.parametrize("start", [start_keep, start_save, start_remove, start_plan])
def test_a_box_stays_while_its_request_runs(site, page, start):
    f, url = site
    dialog, send, held = start(f, url, page)
    page.wait_for_function("() => document.querySelector('[role=dialog] button:disabled')")
    assert button(dialog, send).is_disabled()
    assert button(dialog, "Cancel").is_disabled()
    page.keyboard.press("Escape")
    page.mouse.click(5, 5)
    dialog.press("Enter")
    page.evaluate("new Promise((done) => setTimeout(done))")  # what a close would draw is drawn
    assert dialog.count() == 1
    assert len(held) == 1
    refusal(held[0])
    dialog.get_by_role("alert").get_by_text("not now").wait_for()
    button(dialog, "Cancel").click()
    dialog.wait_for(state="detached")


def test_a_refused_remove_says_it_was_not_removed(site, page):
    f, url = site
    dialog, _, held = start_remove(f, url, page)
    page.wait_for_function("() => document.querySelector('[role=dialog] button:disabled')")
    refusal(held[0])
    dialog.get_by_role("alert").get_by_text("Not removed.").wait_for()


def test_a_refused_start_keeps_the_card(site, page):
    f, url = site
    sent, deletes = [], []
    page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
    dialog = all_built(f, url, page, (409, {"error": {"code": "AGENT_BUSY", "message": "busy"}}), sent)
    button(dialog, "Plan more work").click()
    dialog.get_by_role("alert").get_by_text("busy").wait_for()
    page.wait_for_function("() => !document.querySelector('[role=dialog] button[type=submit]').disabled")
    assert deletes == []
    assert names(f) == ["Search"]
    assert dialog.get_by_role("link").count() == 0


@pytest.mark.parametrize("code, screen", [("PLANNER_ASKS_PO", "inbox"), ("PLANNER_ASKS", "approvals")])
def test_a_planner_that_asks_is_linked(site, page, code, screen):
    f, url = site
    dialog = all_built(f, url, page, (409, {"error": {"code": code, "message": "the planner waits"}}), [])
    button(dialog, "Plan more work").click()
    link = dialog.get_by_role("link", name="See what it asks")
    assert link.get_attribute("href") == f"#/p/demo/{screen}"


def test_an_empty_text_is_not_sent_to_the_planner(site, page):
    f, url = site
    dialog = all_built(f, url, page, (201, {"id": "A-1.1"}), [])
    dialog.get_by_label("What do you want planned?").fill("  \n ")
    assert button(dialog, "Plan more work").is_disabled()


@pytest.mark.parametrize("what", ["a task's link", "M3 Search"], ids=["a task onto a card", "a card onto itself"])
def test_a_drop_that_is_no_other_card_moves_nothing(site, page, what):
    f, url = site
    keep(f, "Search")
    keep(f, "Numbers")
    page.set_viewport_size({"width": 1280, "height": 2000})  # both ends of the drag on screen
    page.goto(url)
    card(page, "M4 Numbers").wait_for()
    button(page, "List").click()  # its tasks are links, which a browser lets you drag
    own = card(page, "M3 Search")
    what = own.get_by_text("Only a sketch") if what.startswith("M") else page.locator("a.tl-item").first
    what.drag_to(own.get_by_text(GOAL, exact=True))  # a drop fires only away from where the drag started
    page.evaluate("new Promise((done) => setTimeout(done))")
    assert page.get_by_role("button", name="Record and move").count() == 0


def test_the_reason_box_names_the_card_that_was_dragged(site, page):
    f, url = site
    keep(f, "Search")
    keep(f, "Numbers")
    page.set_viewport_size({"width": 1280, "height": 2000})
    page.goto(url)
    card(page, "M4 Numbers").get_by_text("Only a sketch").drag_to(card(page, "M3 Search").get_by_text("Only a sketch"))
    page.get_by_label("Why move Numbers? This is recorded as a decision.").wait_for()
