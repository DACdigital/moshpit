"""The Time screen in a real browser, on a phone and on a desktop: the sums, the change against the period before,
the filters and the agent rows.

Skipped when playwright, a browser or ui/dist is missing."""

from datetime import UTC, datetime, timedelta

import pytest

from moshpit import db
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_demo import DEMO_ID, add_events, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

NOTE = ("A task counts in the period it was marked done, with all its agent time, for every agent who worked on it, so "
        "the agents' task counts can add up to more than the crew's, which counts each task once.")

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


def seed_runs(path):
    """Two agents: one hour of the first and half an hour of the second in the last day, two hours the day before."""
    c = db.connect(path)
    c.execute("DELETE FROM run WHERE project_id = ?", (DEMO_ID,))  # only the runs below have time
    for rid, agent, hours_ago, minutes in (("T.1", "A-05", 5, 60), ("T.2", "A-07", 3, 30), ("T.3", "A-05", 36, 120)):
        start = datetime.now(UTC) - timedelta(hours=hours_ago)
        end = start + timedelta(minutes=minutes)
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, exit_reason, started_at, ended_at,"
                  " created_at) VALUES (?, ?, ?, ?, 'build', 'finished', 'completed', ?, ?, ?)",
                  (DEMO_ID, rid, rid, agent, start.isoformat(), end.isoformat(), start.isoformat()))
        add_events(c, rid, start, end)
    c.commit()
    c.close()


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("time")
    seed_demo(tmp / "m.db", tmp / "repo")
    seed_runs(tmp / "m.db")
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


def texts(page, table, row):
    return page.locator(f"table[aria-label='{table}'] {row} td").all_text_contents()


@pytest.mark.parametrize("size", list(SIZES))
def test_the_time_screen_shows_the_crew_its_agents_and_the_change(browser, base_url, size):  # noqa: F811
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}#/p/{DEMO_ID}/time")
        page.get_by_label("Period").select_option("24h")
        page.wait_for_selector("table[aria-label='By activity'] td:text-is('1 h 30 min')")
        assert texts(page, "By activity", "tbody tr:first-child") == ["Agent hours", "1 h 30 min", "−30 min"]
        rows = page.locator("table[aria-label='Agents'] tbody tr")
        assert page.get_by_text(NOTE).is_visible()
        assert [rows.nth(i).locator("td").nth(1).text_content() for i in range(rows.count())] == ["1 h 0 min", "30 min"]
        assert texts(page, "Agents", "tfoot tr")[1] == "1 h 30 min"
        assert texts(page, "Agents", "tbody tr:first-child")[-1] == "n/a (0 tasks)"
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        page.get_by_label("Agent columns").select_option("work")
        assert page.locator("table[aria-label='Agents'] th").all_text_contents()[2] == "Planning"

        page.get_by_label("Role").select_option("reviewer")
        page.wait_for_selector("table[aria-label='By activity'] td:text-is('30 min')")
        assert rows.count() == 1
        page.get_by_label("Model").select_option("local")
        page.wait_for_selector("text=No time recorded")

        page.get_by_label("Model").select_option("")
        page.get_by_label("Role").select_option("")
        page.get_by_label("Period").select_option("all")
        page.wait_for_selector("table[aria-label='By activity'] td:text-is('3 h 30 min')")
        assert page.locator("table[aria-label='By activity'] th").count() == 2  # "all time" has no change column
    finally:
        ctx.close()


@pytest.mark.parametrize(("running", "note"), [
    (1, "1 run has not ended yet, so it is not counted."),
    (2, "2 runs have not ended yet, so they are not counted."),
])
def test_the_note_says_that_runs_have_not_ended(browser, base_url, running, note):  # noqa: F811
    """A run that has not ended may wait for a message, and the crew pages call its agent idle: the note must not
    call the run running."""
    def answer(route):
        response = route.fetch()
        route.fulfill(response=response, json=response.json() | {"running": running})

    ctx = browser.new_context(viewport=SIZES["phone"])
    page = ctx.new_page()
    try:
        page.route("**/time?*", answer)
        page.goto(f"{base_url}#/p/{DEMO_ID}/time")
        page.wait_for_selector("table[aria-label='By activity']")
        assert page.locator("main .note").all_text_contents() == [note]
    finally:
        close_page(page)  # a poll's handler can still be reading its response when the test ends
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_the_agent_dialog_shows_its_time(browser, base_url, size):  # noqa: F811
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}#/p/{DEMO_ID}/crew")
        page.get_by_role("button", name="Garage Gus").click()
        box = page.get_by_role("dialog").locator("section[aria-label='Time']")
        box.locator("dt:text-is('Agent hours') + dd:text-is('3 h 0 min')").wait_for()
        assert box.get_by_text("Tasks done and median time per task count the tasks this agent worked on that were marked done in the period.").is_visible()
        assert box.locator("dt:text-is('Tokens in') + dd").text_content() == "n/a"
        assert box.locator("dt:text-is('First-review approvals') + dd").text_content() == "n/a (0 tasks)"
        box.get_by_label("Time period").select_option("24h")
        box.locator("dt:text-is('Agent hours') + dd:text-is('1 h 0 min')").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        ctx.close()


def test_on_a_phone_the_rows_of_the_summary_tables_end_at_the_same_place(browser, base_url):  # noqa: F811
    ctx = browser.new_context(viewport=SIZES["phone"])
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}#/p/{DEMO_ID}/time")
        page.wait_for_selector("table[aria-label='By activity']")
        ends = [round(page.locator(f"table[aria-label='{name}'] thead tr").bounding_box()["width"])
                for name in ("By activity", "By kind of work")]
        assert ends[0] == ends[1], ends
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        ctx.close()
