"""Feedback notes in the browser: written from any page, kept when saving fails, read back as one list. A real server
and browser. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.test_ui_home_done import finish
from tests.test_ui_resume import DESKTOP, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.test_ui_start_planning import move, served  # noqa: F401  (served is a fixture)
from tests.ui_routes import close_page, pump
from tests.waiting import until

VIEWS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])


def other_project(e):
    e.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at)"
                   " VALUES ('other', 'u-other', 'Recipes', '/nowhere', '2026-01-01T00:00:00Z')")
    e.conn.commit()


def note(e, pid, text, n):
    e.conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at)"
                   " VALUES (?, ?, ?, '/', 'sam', ?)", (f"n{n}", pid, text, f"2026-01-0{n}T10:00:00Z"))
    e.conn.commit()


def open_at(browser, base, path, viewport=DESKTOP):  # noqa: F811
    page = browser.new_page(viewport=viewport)
    page.goto(f"{base}/#{path}")
    return page


def dialog(page):
    return page.get_by_role("dialog", name="New note")


def box(page):
    return dialog(page).get_by_role("textbox", name="Note")


def add_note(page):
    page.get_by_role("button", name="Add note").click()
    box(page).wait_for()


def save(page):
    dialog(page).get_by_role("button", name="Save note").click()


def texts(page):
    notes = page.get_by_role("region", name="Open notes")
    notes.get_by_role("listitem").first.wait_for()
    return [li.locator(".txt").inner_text() for li in notes.get_by_role("listitem").all()]


@VIEWS
def test_a_note_written_on_a_page_is_in_the_list(browser, served, viewport):  # noqa: F811
    base, _e, _app = served
    page = open_at(browser, base, "/p/demo/roadmap", viewport)
    add_note(page)
    dialog(page).get_by_text("Demo, written on the Roadmap page").wait_for()
    assert dialog(page).get_by_role("button", name="Save note").is_disabled()
    box(page).fill("The list jumps when I scroll")
    save(page)
    dialog(page).wait_for(state="detached")
    add_note(page)
    assert box(page).input_value() == ""
    dialog(page).get_by_role("link", name="All notes (1)").click()
    assert texts(page) == ["The list jumps when I scroll"]
    row = page.get_by_role("region", name="Open notes").get_by_role("listitem")
    row.get_by_text("Demo, Roadmap page").wait_for()
    close_page(page)


@VIEWS
def test_a_note_that_cannot_be_saved_stays_in_the_dialog(browser, served, viewport):  # noqa: F811
    base, e, _app = served
    page = open_at(browser, base, "/p/demo", viewport)
    page.route("**/projects/demo/notes", lambda r: r.abort())
    add_note(page)
    box(page).fill("Keep me")
    save(page)
    dialog(page).get_by_role("alert").get_by_text("Not saved").wait_for()
    assert box(page).input_value() == "Keep me"
    page.unroute("**/projects/demo/notes")
    save(page)
    dialog(page).wait_for(state="detached")
    assert [r["text"] for r in e.conn.execute("SELECT text FROM feedback_note")] == ["Keep me"]
    close_page(page)


def test_the_dialog_cannot_be_closed_while_it_saves(browser, served):  # noqa: F811
    base, _e, _app = served
    page = open_at(browser, base, "/p/demo")
    held = []
    page.route("**/projects/demo/notes", held.append)
    add_note(page)
    box(page).fill("Not to be lost")
    save(page)
    until(lambda: held, "the save was asked", pump=pump(page))
    page.keyboard.press("Escape")
    page.mouse.click(5, 5)  # beside the dialog
    dialog(page).get_by_role("button", name="Cancel").click(force=True)
    dialog(page).get_by_role("link", name="All notes").click()
    held[0].abort()
    dialog(page).get_by_role("alert").get_by_text("Not saved").wait_for()
    assert box(page).input_value() == "Not to be lost"
    assert page.url.endswith("#/p/demo")
    page.keyboard.press("Escape")  # once the save has ended it closes again
    dialog(page).wait_for(state="detached")
    add_note(page)
    assert box(page).input_value() == "Not to be lost"  # the press on Cancel did not drop it either
    close_page(page)


def test_what_is_typed_stays_with_its_project(browser, served):  # noqa: F811
    base, e, _app = served
    other_project(e)
    page = open_at(browser, base, "/p/demo")
    add_note(page)
    box(page).fill("About the demo")
    page.keyboard.press("Escape")
    page.goto(f"{base}/#/p/other")
    page.locator("header.top").get_by_text("Recipes").wait_for()
    add_note(page)
    assert box(page).input_value() == ""
    page.keyboard.press("Escape")
    page.goto(f"{base}/#/p/demo")
    page.locator("header.top").get_by_text("Demo", exact=True).wait_for()
    add_note(page)
    assert box(page).input_value() == "About the demo"
    close_page(page)


def test_one_press_saves_one_note(browser, served):  # noqa: F811
    base, e, _app = served
    page = open_at(browser, base, "/p/demo")
    held = []
    page.route("**/projects/demo/notes", held.append)
    add_note(page)
    box(page).fill("Only once")
    save(page)
    until(lambda: held, "the save was asked", pump=pump(page))
    assert dialog(page).get_by_role("button", name="Save note").is_disabled() and box(page).is_disabled()
    held[0].continue_()
    dialog(page).wait_for(state="detached")
    assert len(held) == 1
    close_page(page)


def test_without_a_project_there_is_no_note_button(browser, served):  # noqa: F811
    base, _e, _app = served
    page = browser.new_page(viewport=DESKTOP)

    def no_projects(route):
        reply = route.fetch()
        route.fulfill(response=reply, json={**reply.json(), "projects": []})

    page.route("**/v1/overview", no_projects)
    page.goto(f"{base}/#/notes")
    page.get_by_text("No notes yet").wait_for()
    assert page.get_by_role("button", name="Add note").count() == 0
    close_page(page)


def test_typed_text_survives_closing_the_dialog_and_cancel_drops_it(browser, served):  # noqa: F811
    base, _e, _app = served
    page = open_at(browser, base, "/p/demo")
    add_note(page)
    box(page).press_sequentially("Half a thought")  # key by key: the box keeps the focus
    page.keyboard.press("Escape")
    add_note(page)
    assert box(page).input_value() == "Half a thought"
    dialog(page).get_by_role("button", name="Cancel").click()
    add_note(page)
    assert box(page).input_value() == ""
    close_page(page)


def test_outside_a_project_the_person_picks_one(browser, served):  # noqa: F811
    base, e, _app = served
    other_project(e)
    page = open_at(browser, base, "/")
    add_note(page)
    box(page).fill("Sort the recipes")
    assert dialog(page).get_by_role("button", name="Save note").is_disabled()
    dialog(page).get_by_role("combobox", name="Project").select_option("other")
    save(page)
    dialog(page).wait_for(state="detached")
    assert [(r["project_id"], r["page"]) for r in e.conn.execute("SELECT * FROM feedback_note")] == [("other", "/")]
    close_page(page)


def test_the_list_of_a_project_shows_its_notes_first(browser, served):  # noqa: F811
    base, e, _app = served
    other_project(e)
    note(e, "demo", "older, of this project", 1)
    note(e, "other", "newer, of the other", 2)
    page = open_at(browser, base, "/p/demo/notes")
    assert texts(page) == ["older, of this project", "newer, of the other"]
    page.goto(f"{base}/#/notes")
    page.get_by_role("region", name="Open notes").get_by_role("listitem").first.get_by_text("newer").wait_for()
    assert texts(page) == ["newer, of the other", "older, of this project"]
    close_page(page)


def test_a_list_that_cannot_be_read_says_so_and_counts_nothing(browser, served):  # noqa: F811
    base, _e, _app = served
    page = browser.new_page(viewport=DESKTOP)
    page.route("**/v1/notes", lambda r: r.abort())
    page.goto(f"{base}/#/p/demo/notes")
    page.get_by_text("Cannot reach the moshpit backend").first.wait_for()
    assert page.get_by_text("No notes yet").count() == 0
    add_note(page)
    dialog(page).get_by_role("link", name="All notes", exact=True).wait_for()
    close_page(page)


def test_the_menu_has_one_notes_entry(browser, served):  # noqa: F811
    base, _e, _app = served
    page = open_at(browser, base, "/p/demo")
    menu = page.get_by_role("navigation", name="Project demo")
    menu.get_by_role("link", name="Notes").first.click()
    page.get_by_role("heading", name="Notes").wait_for()
    assert menu.get_by_role("link", name="Notes").count() == 1
    close_page(page)


def test_give_feedback_on_the_finished_page_opens_the_note_dialog(browser, served):  # noqa: F811
    base, e, _app = served
    finish(e)
    page = open_at(browser, base, "/p/demo")
    page.get_by_role("button", name="Give feedback").click()
    box(page).wait_for()
    dialog(page).get_by_text("Demo, written on the Home page").wait_for()
    close_page(page)


def test_on_a_phone_the_button_leaves_the_end_of_a_page_free(browser, served):  # noqa: F811
    base, e, _app = served
    finish(e, titles=tuple(f"Task number {n}" for n in range(12)))
    page = open_at(browser, base, "/p/demo", PHONE)
    move(page).wait_for()
    page.get_by_role("region", name="What was built").wait_for()
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    fab = page.get_by_role("button", name="Add note").bounding_box()
    lowest = page.evaluate("Math.max(...[...document.querySelectorAll('.content *')]"
                           ".filter((el) => el.checkVisibility()).map((el) => el.getBoundingClientRect().bottom))")
    assert lowest <= fab["y"]
    close_page(page)


def plan_card(page):
    move(page).get_by_role("button", name="Plan more work").click()  # the box opens on a press
    return move(page)


@VIEWS
def test_ticked_notes_go_into_plan_more_work_and_can_be_put_back(browser, served, viewport):  # noqa: F811
    base, e, app = served
    other_project(e)
    finish(e)
    note(e, "demo", "Add a cancel link", 1)
    note(e, "demo", "Show prices with VAT", 2)
    note(e, "other", "Sort the recipes", 3)
    page = open_at(browser, base, "/p/demo", viewport)
    card = plan_card(page)
    ticks = card.get_by_role("checkbox")
    ticks.first.wait_for()
    assert ticks.count() == 2 and not ticks.first.is_checked() and not ticks.last.is_checked()
    button = card.get_by_role("button", name="Plan more work")
    assert button.is_disabled()
    card.get_by_role("checkbox", name="Add a cancel link").check()
    button.click()
    until(lambda: any("- note n1: Add a cancel link" in p for c in e.sdk.clients for p in c.prompts), "the planner got the note",
          pump=pump(page))
    page.goto(f"{base}/#/p/demo/notes")
    taken = page.get_by_role("region", name="Taken into a plan")
    taken.get_by_text("Add a cancel link").wait_for()
    assert texts(page) == ["Show prices with VAT", "Sort the recipes"]
    add_note(page)
    dialog(page).get_by_role("link", name="All notes (2)").wait_for()  # the taken one is not counted
    dialog(page).get_by_role("button", name="Cancel").click()
    taken.get_by_role("button", name="Put back").click()
    taken.wait_for(state="detached")
    assert texts(page) == ["Show prices with VAT", "Add a cancel link", "Sort the recipes"]
    close_page(page)


@VIEWS
def test_text_typed_into_plan_more_work_is_kept_as_a_request(browser, served, viewport):  # noqa: F811
    base, e, _app = served
    finish(e)
    page = open_at(browser, base, "/p/demo", viewport)
    card = plan_card(page)
    card.get_by_role("textbox").fill("Add CSV export")
    card.get_by_role("button", name="Plan more work").click()
    until(lambda: any("Add CSV export" in p and "Source: note " in p for c in e.sdk.clients for p in c.prompts),
          "the planner got the request", pump=pump(page))
    page.goto(f"{base}/#/p/demo/notes")
    page.get_by_role("region", name="Taken into a plan").get_by_text("Add CSV export").wait_for()
    close_page(page)


def test_a_note_is_deleted_after_a_yes(browser, served):  # noqa: F811
    base, e, _app = served
    note(e, "demo", "Wrong note\nwith a second line", 1)
    page = open_at(browser, base, "/p/demo/notes")
    notes = page.get_by_role("region", name="Open notes")
    ask = page.get_by_role("dialog", name="Delete note?")
    notes.get_by_role("button", name="Delete").click()
    assert ask.locator("p").inner_text() == "Wrong note\nwith a second line"  # its lines, as in the list
    ask.get_by_role("button", name="Cancel").click()
    assert texts(page) == ["Wrong note\nwith a second line"]
    notes.get_by_role("button", name="Delete").click()
    ask.get_by_role("button", name="Delete").click()
    page.get_by_text("No notes yet").wait_for()
    close_page(page)


def test_a_note_that_cannot_be_deleted_says_why(browser, served):  # noqa: F811
    base, e, _app = served
    note(e, "demo", "Taken meanwhile", 1)
    page = browser.new_page(viewport=DESKTOP)
    read = []
    page.on("response", lambda r: read.append(r) if r.url.endswith("/v1/notes") else None)
    page.goto(f"{base}/#/p/demo/notes")
    # the menu and the list each read the notes, and once more shortly after: then only the refusal can bring news
    until(lambda: len(read) >= 4, "the notes are read", pump=pump(page), observe=lambda: f"{len(read)} reads")
    page.get_by_role("region", name="Open notes").get_by_role("button", name="Delete").click()
    e.conn.execute("UPDATE feedback_note SET taken_at = created_at")
    e.conn.commit()
    page.get_by_role("dialog", name="Delete note?").get_by_role("button", name="Delete").click()
    page.get_by_text("the note is not there any more").wait_for()
    page.get_by_role("region", name="Taken into a plan").get_by_text("Taken meanwhile").wait_for()
    close_page(page)


def test_a_ticked_note_that_went_away_is_dropped_from_the_plan(browser, served):  # noqa: F811
    base, e, _app = served
    finish(e)
    note(e, "demo", "Stays here", 1)
    note(e, "demo", "Goes away", 2)
    page = browser.new_page(viewport=DESKTOP)
    read = []
    page.on("response", lambda r: read.append(r) if r.url.endswith("/v1/notes") else None)
    page.goto(f"{base}/#/p/demo")
    card = plan_card(page)
    for name in ("Stays here", "Goes away"):
        card.get_by_role("checkbox", name=name).check()
    # the menu and the card each read the notes, and once more shortly after: then only the refusal can bring news
    until(lambda: len(read) >= 4, "the notes are read", pump=pump(page), observe=lambda: f"{len(read)} reads")
    e.conn.execute("UPDATE feedback_note SET deleted_at = created_at WHERE id = 'n2'")
    e.conn.commit()
    card.get_by_role("button", name="Plan more work").click()
    page.get_by_text("a ticked note is not open any more").wait_for()
    card.get_by_text("Take in your notes (1 of 1)").wait_for()
    card.get_by_role("button", name="Plan more work").click()
    until(lambda: any("- note n1: Stays here" in p for c in e.sdk.clients for p in c.prompts), "the planner got the note",
          pump=pump(page))
    close_page(page)


def test_nothing_can_be_pressed_twice_while_a_note_changes(browser, served):  # noqa: F811
    base, e, _app = served
    note(e, "demo", "Once only", 1)
    page = open_at(browser, base, "/p/demo/notes")
    held = []
    page.route("**/v1/notes/n1", held.append)
    button = page.get_by_role("region", name="Open notes").get_by_role("button", name="Delete")
    button.click()
    page.get_by_role("dialog", name="Delete note?").get_by_role("button", name="Delete").click()
    until(lambda: held, "the delete was asked", pump=pump(page))
    assert button.is_disabled()
    held[0].continue_()
    page.get_by_text("No notes yet").wait_for()
    close_page(page)


def test_planning_goes_on_when_the_notes_cannot_be_read(browser, served):  # noqa: F811
    base, e, _app = served
    finish(e)
    page = browser.new_page(viewport=DESKTOP)
    page.route("**/v1/notes", lambda r: r.abort())
    page.goto(f"{base}/#/p/demo")
    card = plan_card(page)
    card.get_by_role("alert").wait_for()
    card.get_by_role("textbox", name="What do you want planned?").fill("Add CSV export")
    card.get_by_role("button", name="Plan more work").click()
    until(lambda: any("Add CSV export" in p for c in e.sdk.clients for p in c.prompts), "the planner started",
          pump=pump(page))
    close_page(page)
