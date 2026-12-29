"""The home page of a project whose work is all done: what was built, what the lead decided, how to try it. A real
server and browser. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from moshpit import commands
from moshpit.flow import po
from tests.command_store import set_command
from tests.test_stuck_review import _task
from tests.test_ui_resume import DESKTOP, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.test_ui_start_planning import base, move, open_home, served  # noqa: F401  (fixtures)
from tests.ui_routes import close_page
from tests import task_helpers as tasks

LONG = ("Which file encoding and amount format: UTF-8 with or without a byte order mark, a dot as the decimal"
        " separator and no thousands separator at all?")
ANSWER = "Read the file as UTF-8 and accept a byte order mark. " * 6 + "The end."
VIEWS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])


def finish(e, decisions=0, titles=("Read the CSV file",)):
    for title in titles:
        tid = _task(e.conn, "done")
        e.conn.execute("UPDATE task SET title = ? WHERE id = ?", (title, tid))
    project = dict(e.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    for n in range(1, decisions + 1):
        po.add(e.conn, project, LONG if n == decisions else f"Question number {n}?",
               ANSWER if n == decisions else f"Answer {n}.", by="lead (autonomous)")
    e.conn.commit()


def lead_signed(e):
    for n, phase in enumerate(("discovery", "design")):
        e.conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                       " decider_kind, created_at) VALUES ('demo', ?, ?, 'phase', 'Sign', ?, 'lead', 'lead', 'approved',"
                       " 'lead', '2026-01-01T00:00:00Z')", (f"AP-9{n}", f"u-9{n}", json.dumps({"phase_id": phase})))
    e.conn.commit()


def fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@VIEWS
def test_what_was_built_and_the_newest_three_decisions(browser, served, viewport):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e, decisions=5, titles=("Read the CSV file", "Report input errors"))
    e.conn.execute("UPDATE task SET pr_number = 12, pr_url = 'https://github.com/o/r/pull/12' WHERE title LIKE 'Read%'")
    e.conn.commit()
    lead_signed(e)
    page = open_home(browser, base, viewport)
    move(page).get_by_role("heading", name="Built: 2 of 2 tasks are done").wait_for()
    assert move(page).get_by_role("textbox").count() == 0  # the box opens on a press
    built = page.get_by_role("region", name="What was built")
    rows = built.get_by_role("listitem")
    assert rows.nth(0).inner_text().split("\n") == ["Read the CSV file", "#12"]
    assert built.get_by_role("link", name="#12").get_attribute("href") == "https://github.com/o/r/pull/12"
    assert rows.nth(1).inner_text().split("\n") == ["Report input errors", "merged into main"]
    lead = page.get_by_role("region", name="The lead decided 5 things for you")
    lines = lead.get_by_role("button", expanded=False)
    assert [t.split("\n")[0] for t in lines.all_inner_texts()] == ["D-5", "D-4", "D-3"]
    assert lines.nth(0).bounding_box()["height"] < 60  # one line
    assert not lead.get_by_text("The end.").is_visible() and lead.get_by_text("Lead also signed").count() == 0
    assert lead.get_by_text("signed Discovery").count() == 0
    lines.nth(0).click()
    whole = lead.get_by_text("The end.")
    whole.wait_for()
    assert whole.inner_text() == ANSWER  # never cut
    question = lead.get_by_role("button", expanded=True).get_by_text(LONG)
    assert question.evaluate("q => q.scrollWidth <= q.clientWidth")  # the whole question too: no ellipsis
    assert fits(page)
    lead.get_by_role("button", expanded=True).click()  # a second press closes it
    whole.wait_for(state="hidden")
    lead.get_by_role("button", name="Show all 5").click()
    lead.get_by_text("The lead also signed Discovery and Design for you.").wait_for()
    assert lead.get_by_role("button", name="D-").count() == 5
    assert page.get_by_role("region", name="Try it").count() == 0  # no start command was accepted
    assert page.get_by_role("button", name="Give feedback").count() == 1
    assert fits(page)
    close_page(page)


@VIEWS
def test_give_feedback_is_in_the_card_next_to_plan_more_work(browser, served, viewport):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    page = open_home(browser, base, viewport)
    plan = move(page).get_by_role("button", name="Plan more work")
    give = move(page).get_by_role("button", name="Give feedback")
    give.wait_for()
    first, second = plan.bounding_box(), give.bounding_box()
    if viewport == DESKTOP:
        assert second["y"] == first["y"] and second["x"] > first["x"] + first["width"]
    else:  # no room for both in one row
        assert second["x"] == first["x"] and second["y"] >= first["y"] + first["height"]
    assert second["height"] == first["height"] >= 44
    assert page.get_by_role("button", name="Give feedback").count() == 1
    plan.click()
    text = move(page).get_by_role("textbox", name="What do you want planned?")
    text.wait_for()
    assert give.bounding_box()["y"] > text.bounding_box()["y"]  # still there once the box is open
    give.click()
    page.get_by_role("dialog").get_by_text("Demo, written on the Home page").wait_for()
    assert fits(page)
    close_page(page)


def test_plan_more_work_with_nothing_built_has_no_give_feedback(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    _task(e.conn, "cancelled")
    e.conn.commit()
    page = open_home(browser, base)
    move(page).get_by_role("textbox", name="What do you want planned?").wait_for()
    assert page.get_by_role("button", name="Give feedback").count() == 0
    close_page(page)


def test_with_three_decisions_or_fewer_there_is_nothing_to_show_more_of(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e, decisions=1)
    lead_signed(e)
    page = open_home(browser, base)
    lead = page.get_by_role("region", name="The lead decided 1 thing for you")
    lead.get_by_text("The lead also signed Discovery and Design for you.").wait_for()
    assert lead.get_by_role("button", name="Show all").count() == 0
    close_page(page)


def test_without_decisions_there_is_no_decisions_section(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    page = open_home(browser, base)
    page.get_by_role("region", name="What was built").wait_for()
    assert page.get_by_role("region", name="The lead decided").count() == 0
    close_page(page)


def test_a_link_that_is_not_https_is_not_linked(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    e.conn.execute("UPDATE task SET pr_number = 3, pr_url = 'javascript:alert(1)'")
    e.conn.commit()
    page = open_home(browser, base)
    built = page.get_by_role("region", name="What was built")
    built.get_by_text("merged into main").wait_for()
    assert built.get_by_role("link").count() == 0
    close_page(page)


def test_typed_text_is_not_folded_away_on_coming_back(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    page = open_home(browser, base)
    move(page).get_by_role("button", name="Plan more work").click()
    move(page).get_by_role("textbox").fill("Add CSV export")
    page.get_by_role("link", name="Runs", exact=True).first.click()
    page.get_by_role("region", name="Your move").wait_for(state="detached")
    page.go_back()
    assert move(page).get_by_role("textbox").input_value() == "Add CSV export"
    close_page(page)


def parts(page):
    """What the closed line holds on a finished project. By label, not by role: a role does not find what is closed."""
    return [page.locator(f'[aria-label="{name}"]') for name in ("Accepted commands", "Dispatcher", "Advisor")] + [
        page.locator(".crewgrid")]


@VIEWS
def test_crew_and_settings_are_one_closed_line_when_all_is_built(browser, served, viewport):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    page = open_home(browser, base, viewport)
    line = page.locator("summary", has_text="Crew and settings")
    line.wait_for()
    assert line.bounding_box()["height"] >= 44
    for part in parts(page):
        part.wait_for(state="attached")
        assert not part.is_visible()
    line.click()
    for part in parts(page):
        part.wait_for()
    assert fits(page)
    close_page(page)


def test_a_command_to_review_stays_outside_the_closed_line(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    commands.propose(e.conn, "demo", "setup", "npm ci", ".moshpit/project.yaml", None, "from the repository")
    e.conn.commit()
    page = open_home(browser, base)
    page.get_by_role("region", name="Commands to review").wait_for()
    accepted = page.locator('[aria-label="Accepted commands"]')
    accepted.wait_for(state="attached")
    assert not accepted.is_visible()
    close_page(page)


def test_a_finding_stays_outside_the_closed_line(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    e.conn.execute("INSERT INTO team_finding (project_id, id, task_id, run_id, agent_id, fact, checked, files, created_at)"
                   " VALUES ('demo', 'F-1', 'T-1', 'r', 'a', 'a fact', 'ran it', '[]', '2026-01-01T00:00:00+00:00')")
    e.conn.commit()
    page = open_home(browser, base)
    page.locator("summary", has_text="Crew and settings").wait_for()
    page.get_by_role("region", name="Finding F-1").wait_for()
    assert page.locator('[aria-label="Finding F-1"]').count() == 1  # not a second list behind the line
    close_page(page)


def test_a_paused_dispatcher_stays_outside_the_closed_line(browser, served):  # noqa: F811
    base, e, app = served  # noqa: F811
    finish(e)
    app.state.flow.dispatcher.pause("demo", "operator", "lunch")
    page = open_home(browser, base)
    page.locator("summary", has_text="Crew and settings").wait_for()
    card = page.get_by_role("region", name="Dispatcher")
    card.get_by_text("Paused by operator: lunch").wait_for()
    assert card.count() == 1 and not page.locator('[aria-label="Advisor"]').is_visible()
    assert page.locator('[aria-label="Dispatcher"]').count() == 1  # not a second one behind the line
    card.get_by_role("textbox").fill("back")
    card.get_by_role("button", name="Resume").click()
    card.wait_for(state="hidden")  # nothing needs the person: it goes behind the line with the rest
    close_page(page)


def test_a_failed_commands_request_keeps_the_crew_and_settings(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    page = browser.new_page(viewport=DESKTOP)
    page.route("**/commands", lambda route: route.fulfill(status=500, body="no"))
    page.goto(f"{base}/#/p/demo")
    page.get_by_role("alert").filter(has_text="Could not load the commands to review.").wait_for()
    page.locator("summary", has_text="Crew and settings").click()
    for name in ("Dispatcher", "Advisor"):
        page.get_by_role("region", name=name).wait_for()
    page.locator(".crewgrid").wait_for()
    close_page(page)


def test_a_refused_copy_is_said(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    set_command(e.conn, "mobile_start", "npm run dev")
    page = open_home(browser, base)
    box = page.get_by_role("region", name="Try it")
    box.wait_for()
    page.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(new Error('The copy was refused.')) }")
    box.get_by_role("button", name="Copy").click()
    box.get_by_role("alert").filter(has_text="The copy was refused.").wait_for()
    assert box.get_by_role("button", name="Copy").is_visible()  # not "Copied"
    close_page(page)


def test_a_character_that_does_not_show_is_marked_in_the_command(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    set_command(e.conn, "mobile_start", "open 'a\u202egnp.exe'")
    set_command(e.conn, "setup", "npm ci")
    page = open_home(browser, base)
    code = page.get_by_role("region", name="Try it").locator("code")
    code.wait_for()
    assert code.inner_text() == "npm ci\nopen 'a[U+202E]gnp.exe'"  # still two lines
    close_page(page)


@pytest.mark.parametrize("word,marked", [
    ("ząół", False),  # Polish: accented Latin letters stay plain
    ("a\u0430", True),  # Cyrillic a, a look-alike of the ASCII a
    ("a\u0440", True),  # Cyrillic r
    ("a\u2044", True),  # fraction slash
    ("a\uff1b", True),  # fullwidth semicolon
    ("a\u2013", True),  # en dash
    ("a\u2800", True),  # Braille blank
    ("a\u05d0", True),  # Hebrew alef, a letter that turns the text around
    ("a\u0131", True),  # Turkish dotless i, which passes for i
    ("a\u200b", True),  # zero-width space, which does not show
], ids=["polish", "cyrillic-a", "cyrillic-r", "fraction-slash", "fullwidth-semicolon",
        "en-dash", "braille-blank", "hebrew-alef", "dotless-i", "zero-width-space"])
def test_only_accented_letters_stay_unmarked_in_the_command(browser, served, word, marked):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    set_command(e.conn, "mobile_start", word)
    page = open_home(browser, base)
    code = page.get_by_role("region", name="Try it").locator("code")
    code.wait_for()
    text = code.inner_text()
    if marked:
        assert f"[U+{ord(word[-1]):04X}]" in text  # the look-alike and hidden characters are named
    else:
        assert text == "'ząół'"  # the accented Latin letters stay plain, and none of them is dropped
    close_page(page)


def test_the_closed_line_is_closed_again_on_another_project(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    e.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, current_phase)"
                   " SELECT 'other', 'u-other', 'Other', repo_path || '-other', created_at, 'build'"
                   " FROM project WHERE id = 'demo'")
    tid = tasks.create_task(e.conn, "other", "Another thing", actor_id="t")
    e.conn.execute("UPDATE task SET status = 'done' WHERE project_id = 'other' AND id = ?", (tid,))
    set_command(e.conn, "test", "true", pid="other")  # commits
    page = open_home(browser, base)
    page.goto(f"{base}/#/p/other")
    line = page.locator("summary", has_text="Crew and settings")
    line.wait_for()
    page.goto(f"{base}/#/p/demo")
    page.get_by_role("region", name="What was built").get_by_text("Read the CSV file").wait_for()
    line.click()
    page.locator(".crewgrid").wait_for()
    page.goto(f"{base}/#/p/other")
    page.get_by_role("region", name="What was built").get_by_text("Another thing").wait_for()
    line.wait_for()
    assert page.locator("details.fold").get_attribute("open") is None
    close_page(page)


def test_while_work_is_open_the_crew_is_on_the_page_as_before(browser, served):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    _task(e.conn, "stuck")
    page = open_home(browser, base)
    for part in parts(page):
        part.wait_for()
    assert not page.locator("summary", has_text="Crew and settings").is_visible()
    close_page(page)


def test_while_work_is_open_a_paused_dispatcher_keeps_its_place(browser, served):  # noqa: F811
    base, e, app = served  # noqa: F811
    finish(e)
    _task(e.conn, "stuck")
    app.state.flow.dispatcher.pause("demo", "operator", "lunch")
    page = open_home(browser, base)
    card = page.get_by_role("region", name="Dispatcher")
    card.get_by_text("Paused by operator: lunch").wait_for()
    advisor = page.get_by_role("region", name="Advisor")
    advisor.wait_for()
    assert card.bounding_box()["y"] < advisor.bounding_box()["y"]
    close_page(page)


@VIEWS
def test_try_it_copies_the_accepted_start_command(browser, served, viewport):  # noqa: F811
    base, e, _app = served  # noqa: F811
    finish(e)
    repo = e.conn.execute("SELECT repo_path FROM project WHERE id = 'demo'").fetchone()[0]
    with open(f"{repo}/.moshpit/project.yaml", "a") as f:
        f.write('\nmobile_check:\n  url: "http://127.0.0.1:{port}/"\n')
    set_command(e.conn, "mobile_start", "python3 serve.py " + "a-long-folder-name/" * 6 + "site --port {port}")
    set_command(e.conn, "setup", "npm ci")
    page = open_home(browser, base, viewport)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    box = page.get_by_role("region", name="Try it")
    box.get_by_role("button", name="Copy").click()
    box.get_by_role("button", name="Copied").wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == box.locator("code").inner_text()
    setup, start = box.locator("code").inner_text().split("\n")  # one block, both lines copied
    assert setup == "npm ci"
    assert start.startswith("python3 serve.py a-long-folder-name/") and start.endswith("--port 8000")
    assert box.get_by_role("link", name="http://127.0.0.1:8000/").get_attribute("href") == "http://127.0.0.1:8000/"
    top = [box.get_by_text(text).bounding_box()["y"] for text in (f"Run it in {repo}", "npm ci", "Then open")]
    assert top == sorted(top)  # the folder above the block, the address below it
    assert box.get_by_role("textbox").count() == 0
    assert fits(page)
    close_page(page)
