"""Compare screen in a real browser: the role picker, the best-value mark, n/a cells, the one-agent hint and
the fit on a 390 px phone.

Skipped when playwright, a browser or ui/dist is missing."""

import json
from datetime import datetime
import shutil
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, add_events, seed_demo
from tests.ui_routes import close_page, pump, wait_for_frame
from tests.ui_server import serve
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
T0 = "2026-01-05T"
# The compare table, column by column: 0 agent, 1 Runs, 2 Done, 3 Open, 4 First pass, 5 Test fails,
# 6 Stuck, 7 Cost, 8 Per done, 9 Median run. Done, First pass, Test fails, Stuck, Per done and Median run
# are ranked and can carry a best mark; Runs, Open and Cost never are.


def seed_compare_agents(path):
    """Compare fixture data. The analyst role (plan mode, so never the default role) gets three agents: A-02 from
    the template with no work at all, plus A-90 and A-91 with different finished work, so every ranked column has
    a winner and Stuck ties at zero. The advisor role (also plan mode) gets a second agent, so the picker has
    two comparable roles to move between."""
    c = db.connect(path)
    now = db.now()

    def ins(table, **kw):
        kw = {"project_id": DEMO_ID, **kw}
        c.execute(f"INSERT INTO {table} ({', '.join(kw)}) VALUES ({', '.join('?' * len(kw))})", list(kw.values()))

    for aid, name in (("A-90", "Echo Vale"), ("A-91", "Silent Sol")):
        ins("agent", id=aid, uid=db.new_uid(), role_id="analyst", stage_name=name, def_status="active",
            created_by="test", avatar=json.dumps({"seed": 7}), created_at=now)
    # no runs or tasks: this agent only makes the advisor role comparable
    ins("agent", id="A-92", uid=db.new_uid(), role_id="advisor", stage_name="Second Advisor", def_status="active",
        created_by="test", avatar=json.dumps({"seed": 8}), created_at=now)

    def run(rid, agent, start, end):
        ins("run", id=rid, uid=db.new_uid(), agent_id=agent, mode="build", status="finished" if end else "running",
            started_at=T0 + start, ended_at=(T0 + end) if end else None, created_at=now)
        if end:
            add_events(c, rid, datetime.fromisoformat(T0 + start), datetime.fromisoformat(T0 + end))

    def usage(rid, micro):
        ins("usage_record", uid=db.new_uid(), run_id=rid, ts=now, model="m", cost_estimate_usd_micro=micro, created_at=now)

    def task(tid, agent, status):
        ins("task", id=tid, uid=db.new_uid(), phase_id="build", title=tid, status=status, agent_id=agent,
            branch=f"task/{tid}", created_by="test", created_at=now)

    def review(tid, verdict, at):
        ins("review", uid=db.new_uid(), task_id=tid, verdict=verdict, created_at=T0 + at)

    def test(tid, outcome):
        ins("test_result", uid=db.new_uid(), task_id=tid, kind="tests", command="pytest", outcome=outcome, ran_at=now)

    # A-90: two ended runs of 10 and 40 minutes (median 25), $4.00 spent, two done tasks of which the first
    # passed review at first look (50%), one test fail of three, one stuck approval
    run("R-201", "A-90", "10:00:00", "10:10:00")
    run("R-202", "A-90", "11:00:00", "11:40:00")
    usage("R-201", 1_000_000)
    usage("R-202", 3_000_000)
    task("T-201", "A-90", "done")
    task("T-202", "A-90", "done")
    # backlog, not building: the server's stalled pass restarts every building task at boot, which would
    # add a failed run of its own to the row. Backlog still counts as an open task.
    task("T-203", "A-90", "backlog")
    review("T-201", "changes", "10:20:00")  # the oldest review of T-201 is "changes", so it is not a first pass
    review("T-201", "approve", "10:30:00")
    review("T-202", "approve", "11:50:00")
    test("T-201", "fail")
    test("T-201", "pass")
    test("T-202", "pass")
    test("T-203", "skipped")
    ins("approval", id=f"AP-{db.new_uid()[-6:]}", uid=db.new_uid(), gate="stuck", title="stuck", agent_id="A-90",
        payload=json.dumps({"reason": "ended without done"}), configured_mode="human", mode="human", created_at=now)

    # A-91: one 60 minute run, $1.00 spent, one done task approved at first look, its test passes, no stuck
    run("R-203", "A-91", "09:00:00", "10:00:00")
    usage("R-203", 1_000_000)
    task("T-204", "A-91", "done")
    review("T-204", "approve", "10:10:00")
    test("T-204", "pass")
    c.commit()
    c.close()


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("compare")
    seed_demo(tmp / "m.db", tmp / "repo")
    seed_compare_agents(tmp / "m.db")
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def open_compare(browser, base_url):
    """The compare page on a phone, on its default role (the build role with the most agents: one agent, no
    work). Waits for the picker to show role names, which needs the project detail as well as the comparison."""
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    page.goto(f"{base_url}#/p/{DEMO_ID}/compare")
    # option elements are never "visible" to playwright; attached means the detail and the comparison loaded
    page.wait_for_selector("select[aria-label='Role to compare'] option:text-is('Business analyst')", state="attached")
    page.wait_for_selector("table.cmp tbody tr td b:text-is('Prompt Injection')")
    return ctx, page


def show_analyst(page):
    page.get_by_label("Role to compare").select_option("analyst")
    page.wait_for_selector("table.cmp tbody tr td b:text-is('Silent Sol')")


def row_values(page, row):
    """The nine number cells of a row; the agent name in column 0 is read separately."""
    tr = page.locator("table.cmp tbody tr").nth(row)
    return [tr.locator("td").nth(i).text_content().strip() for i in range(1, 10)]


def cell(page, row, col):
    return page.locator("table.cmp tbody tr").nth(row).locator("td").nth(col)


def test_role_picker_lists_roles_with_agents_and_switches(browser, base_url):
    ctx, page = open_compare(browser, base_url)
    try:
        picker = page.get_by_label("Role to compare")
        assert picker.is_visible()
        # the advisor and analyst roles have two or more agents; the current role is always offered too
        assert picker.locator("option").all_text_contents() == [
            "Business advisor", "Agentic engineer", "Business analyst"]
        assert picker.input_value() == "agentic-engineer"
        picker.select_option("analyst")
        page.wait_for_selector("table.cmp tbody tr td b:text-is('Silent Sol')")
        assert picker.input_value() == "analyst"
        assert page.locator("table.cmp tbody tr").count() == 3
        # the single-agent default role stays on offer after a switch, so there is a way back to it
        everything = ["Business advisor", "Agentic engineer", "Business analyst"]
        assert picker.locator("option").all_text_contents() == everything
        picker.select_option("advisor")
        page.wait_for_selector("table.cmp tbody tr td b:text-is('Detour Dee')")
        assert picker.input_value() == "advisor"
        # the advisor view holds the template agent and the seeded second agent, ordered by agent id
        assert [page.locator("table.cmp tbody tr").nth(i).locator("td b").text_content()
                for i in range(2)] == ["Detour Dee", "Second Advisor"]
        assert picker.locator("option").all_text_contents() == everything
        # neither advisor has any work, so every column ties and nothing is marked
        assert page.locator("table.cmp td.best").count() == 0
        picker.select_option("agentic-engineer")
        page.wait_for_selector("table.cmp tbody tr td b:text-is('Prompt Injection')")
        assert picker.input_value() == "agentic-engineer"
    finally:
        ctx.close()


def test_best_value_is_marked_per_column(browser, base_url):
    ctx, page = open_compare(browser, base_url)
    try:
        show_analyst(page)
        assert page.locator("table.cmp thead th").all_text_contents() == [
            "Agent", "Runs", "Done", "Open", "First pass", "Test fails", "Stuck", "Cost", "Per done", "Median run",
            "Agent hours", "Tests and checks", "Review rounds", "Median task time", "Tokens in / out"]
        # rows are ordered by agent id: A-02 (no work), A-90, A-91
        names = [page.locator("table.cmp tbody tr").nth(i).locator("td b").text_content() for i in range(3)]
        assert names == ["Null Pointer Sister", "Echo Vale", "Silent Sol"]
        assert row_values(page, 0) == ["0", "0", "0", "n/a", "n/a", "0", "$0.00", "n/a", "n/a"]
        assert row_values(page, 1) == ["2", "2", "1", "50%", "33%", "1", "$4.00", "$2.00", "25 min"]
        assert row_values(page, 2) == ["1", "1", "0", "100%", "0%", "0", "$1.00", "$1.00", "60 min"]

        # each ranked column marks its winner: (row, column) -> the marked cell's text
        best = {(1, 2): "2",  # Done: Echo Vale finished 2 tasks
                (1, 9): "25 min",  # Median run: 10 and 40 minutes
                (2, 4): "100%",  # First pass: Silent Sol's only task passed at first look
                (2, 5): "0%",  # Test fails: none of its tests failed
                (0, 6): "0",  # Stuck: ties at zero with Silent Sol
                (2, 6): "0",
                (2, 8): "$1.00"}  # Per done: $1.00 beats $2.00
        for (row, col), text in best.items():
            c = cell(page, row, col)
            assert c.text_content().strip() == text, f"row {row}, column {col}"
            assert "best" in c.get_attribute("class").split()
            assert c.get_attribute("title") == "Best in this column"
            assert c.locator("svg use[href='#i-check']").count() == 1
        assert page.locator("table.cmp td.best").count() == len(best)
        # columns without a best are never marked, even where the values differ (runs 0/2/1, open 0/1/0,
        # cost $0/$4/$1); and a marked cell never sits in an unranked column
        for col in (1, 3, 7):
            for row in range(3):
                assert "best" not in (cell(page, row, col).get_attribute("class") or "").split()
    finally:
        ctx.close()


def test_na_cells_for_agents_without_work(browser, base_url):
    ctx, page = open_compare(browser, base_url)
    try:
        # the default role's single agent has no runs, tasks or reviews: the four columns that can be
        # null show n/a, while counts and money still show numbers
        assert page.locator("table.cmp tbody tr td b").first.text_content() == "Prompt Injection"
        assert row_values(page, 0) == ["0", "0", "0", "n/a", "n/a", "0", "$0.00", "n/a", "n/a"]
        # the same holds for the agent with no work inside the three-agent role, next to agents with data
        show_analyst(page)
        assert row_values(page, 0) == ["0", "0", "0", "n/a", "n/a", "0", "$0.00", "n/a", "n/a"]
        assert row_values(page, 1)[3] == "50%"  # First pass shows a number where the empty agent shows n/a
    finally:
        ctx.close()


def test_one_agent_hint_shows_until_the_role_has_a_second_agent(browser, base_url):
    ctx, page = open_compare(browser, base_url)
    try:
        note = page.locator("main .note")
        assert note.is_visible()
        text = note.text_content()
        assert "Agents of the role AGENTIC." in text
        assert "The best value in each column is marked." in text
        assert "Add a second agent of this role to compare." in text
        # one agent: nothing to rank, so no cell is marked
        assert page.locator("table.cmp td.best").count() == 0
        # the role with three agents compares, and the hint is gone
        show_analyst(page)
        text = page.locator("main .note").text_content()
        assert "Agents of the role ANALYST." in text
        assert "Add a second agent of this role to compare." not in text
    finally:
        ctx.close()


def test_fits_a_390_px_phone(browser, base_url):
    def page_fits():
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        # a phone widens its layout viewport to fit wide content, so both are held to the screen width
        assert w[0] <= PHONE["width"] and w[1] == PHONE["width"], f"the compare page scrolls sideways: {w}"
        # nor may anything but the table scroll or cut its content sideways inside the page
        clipped = page.evaluate("""() => [...document.querySelectorAll('main, main *:not(table.cmp)')]
            .filter(e => e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible')
            .map(e => e.tagName + '.' + e.className)""")
        assert clipped == [], f"content is cut or scrolls sideways: {clipped}"
        # the role tag of each agent reads as one line, not one letter under another
        lines = page.locator("table.cmp td .rl").evaluate_all("""tags => tags.map(t => {
            const r = document.createRange(); r.selectNodeContents(t);
            return new Set([...r.getClientRects()].map(c => Math.round(c.top))).size })""")
        assert lines == [1] * page.locator("table.cmp tbody tr").count(), f"lines per role tag: {lines}"
        box = page.locator("table.cmp").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 0.5, "the table pushes the page wider than the screen"

    def last_column_reachable():
        # the table scrolls inside its own box on a phone: scroll it to the end and the last header is on screen
        # a script can scroll a hidden overflow too, a finger cannot
        assert page.locator("table.cmp").evaluate("t => getComputedStyle(t).overflowX") in ("auto", "scroll")
        page.evaluate("() => { const t = document.querySelector('table.cmp'); t.scrollLeft = t.scrollWidth }")
        box = page.locator("table.cmp thead th").last.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 0.5, "the last column is out of reach at 390 px"

    ctx, page = open_compare(browser, base_url)
    try:
        page_fits()
        last_column_reachable()
        show_analyst(page)
        page_fits()
        last_column_reachable()
    finally:
        ctx.close()


def test_the_time_figures_are_extra_columns(browser, base_url):
    """A-90 ran 10 and 40 minutes on no task, with usage records that hold no tokens; A-02 has no runs."""
    ctx, page = open_compare(browser, base_url)
    try:
        show_analyst(page)

        def cells(row):
            return [cell(page, row, col).text_content().strip() for col in range(10, 15)]

        page.wait_for_selector("table.cmp tbody td:text-is('50 min')")
        assert cells(0) == ["n/a"] * 5
        assert cells(1) == ["50 min", "0 s", "n/a (0 tasks)", "n/a (0 tasks)", "0 / 0"]
        assert page.get_by_text("Done counts the tasks assigned to each agent; Median task time counts the done tasks each agent worked on.").is_visible()
    finally:
        ctx.close()


def test_a_failed_time_request_is_shown_and_can_be_tried_again(browser, base_url):
    ctx = browser.new_context(viewport=PHONE)
    page = ctx.new_page()
    failed = []

    def fails_until_a_click(route):
        # not until the test takes the route away: a reload on a live event could then succeed and take the button
        # with it, before it is pressed
        if route.request.frame.evaluate("window.pressed === true"):
            route.continue_()
        else:
            failed.append(1)
            route.fulfill(status=500, json={"detail": "boom"})

    try:
        page.add_init_script("document.addEventListener('click', () => { window.pressed = true }, true)")
        page.route("**/time?*", fails_until_a_click)
        page.goto(f"{base_url}#/p/{DEMO_ID}/compare")
        alert = page.get_by_role("alert")
        alert.get_by_text("Could not load the time figures.").wait_for()
        # the screen loads once more by itself right after it opens, and a live event can load it again: wait for at
        # least two failed loads (the count can skip), after that one only the button loads again
        until(lambda: len(failed) >= 2, "the second load by itself", pump=pump(page))
        wait_for_frame(page)  # the header that lands late pushes the button down
        page.get_by_role("button", name="Try again").click()
        alert.wait_for(state="detached")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("width", [390, 1280, 1440], ids=["phone", "laptop", "desktop"])
def test_a_table_wider_than_the_window_scrolls_inside_itself(browser, base_url, width):
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    page = ctx.new_page()
    name = "W" * 40  # the longest name an agent can have, with no place to break

    def long_names(route):
        response = route.fetch()
        data = response.json()
        for row in data["agents"]:
            row["agent"]["stage_name"] = name
        route.fulfill(response=response, json=data)

    def big_numbers(route):
        response = route.fetch()
        data = response.json()
        data["agents"] = [{"agent_id": "A-11", "agent_seconds": 3_600_000, "kinds": {"tests": 3_600_000},
                           "review_rounds": 12.5, "reviewed_tasks": 4000, "median_task_seconds": 3_600_000,
                           "tasks_done": 4000, "tokens_in": 9_999_999_999, "tokens_out": 9_999_999_999}]
        route.fulfill(response=response, json=data)

    try:
        page.route(lambda url: "/v1/" in url and "/compare" in url, long_names)
        page.route(lambda url: "/v1/" in url and "/time" in url, big_numbers)
        page.goto(f"{base_url}#/p/{DEMO_ID}/compare")
        page.wait_for_selector("table.cmp td:text-is('9,999,999,999 / 9,999,999,999')", state="attached")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # scrolled to the last column, the name is still on screen and leaves room beside it
        seen = page.evaluate("""(() => {
            const table = document.querySelector('table.cmp')
            const box = table.scrollWidth > table.clientWidth ? table : table.parentElement
            box.scrollLeft = box.scrollWidth
            const b = box.getBoundingClientRect(), cell = table.querySelector('tbody td').getBoundingClientRect()
            const last = table.querySelector('tbody td:last-child').getBoundingClientRect()
            return {scrolled: box.scrollLeft, left: cell.left - b.left, share: cell.width / b.width,
                    past: last.right - b.right}
        })()""")
        assert seen["scrolled"] > 0 or width == 1440, seen  # with the name wrapped it fits a 1440 px window
        assert abs(seen["left"]) <= 1 and seen["share"] <= 0.6 and seen["past"] <= 1, seen
    finally:
        close_page(page)  # a reload's handler can still be reading its response
        ctx.close()
