"""The builder's report on the merge card and on the task page. Skipped without playwright, a browser or ui/dist."""

import pytest

from moshpit import db
from moshpit.events import append_run_event
from moshpit.gates import approvals
from moshpit.workers import browser_log
from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

LONG = "python3 -m pytest tests/test_the_total_of_a_cart_with_two_codes_and_a_removed_line.py " * 3
NO_BROWSER = "no browser: the app did not answer on its address"
LONG_PATH = "/bookings/" + "a" * 120  # no break point of its own
# (what the tool was given, ok, answer); ok None: the run ended before the answer
STEPS = [({"action": "open", "path": LONG_PATH}, True, "at x"),
         ({"action": "fill", "target": "#name", "text": "Sam Reed"}, True, "filled"),
         ({"action": "click", "target": "<b>Book</b>"}, False, "the call was refused"),
         ({"action": "picture", "size": "phone"}, None, ""),
         *[({"action": "open", "path": f"/step-{n}"}, True, "at x") for n in range(5)]]


def log_browser(conn, run_id, steps):
    for n, (given, ok, answer) in enumerate(steps):
        append_run_event(conn, None, DEMO_ID, run_id, "tool_call",
                         {"id": f"b{n}", "name": browser_log.TOOL, "input": browser_log.logged_input(given)})
        if ok is not None:
            append_run_event(conn, None, DEMO_ID, run_id, "tool_result", {"id": f"b{n}", "ok": ok, "summary": answer})


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("task-evidence")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        conn.execute("UPDATE run SET task_id = 'T-2' WHERE project_id = ? AND id = 'R-91'", (DEMO_ID,))
        conn.execute("UPDATE run SET task_id = 'T-3' WHERE project_id = ? AND id = 'R-90'", (DEMO_ID,))
        conn.commit()
        log_browser(conn, "R-91", STEPS)  # nine: more than fit unfolded
        log_browser(conn, "R-90", STEPS[:8])
        append_run_event(conn, None, DEMO_ID, "R-90", "system", {"event": "done", "summary": "Eight steps", "evidence": {
            "scenarios": [{"title": "eight", "command": "make", "result": "pass", "note": ""}]}})
        # T-4: a UI task whose browser did not start
        conn.execute("UPDATE task SET role_id = 'frontend-dev' WHERE project_id = ? AND id = 'T-4'", (DEMO_ID,))
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, task_id, mode, started_at, created_at)"
                     " SELECT project_id, 'R-95', 'u-r95', agent_id, 'T-4', mode, started_at, created_at FROM run"
                     " WHERE project_id = ? AND id = 'R-91'", (DEMO_ID,))
        conn.commit()
        log_browser(conn, "R-95", [({"action": "open", "path": "/book"}, True, NO_BROWSER + ". Go on without it.")])
        append_run_event(conn, None, DEMO_ID, "R-95", "system", {"event": "done", "summary": "A booking form", "evidence": {
            "scenarios": [{"title": "books", "command": "make", "result": "pass", "note": ""}]}})
        append_run_event(conn, None, DEMO_ID, "R-91", "system", {"event": "done", "summary": "Added a second code to the cart", "evidence": {
            "scenarios": [{"title": "two codes", "command": LONG, "result": "pass", "note": "with two codes"}]}})
        approvals.raise_gate(conn, None, DEMO_ID, "merge", "Merge the cart", task_id="T-2",
                             payload={"evidence": "1 scenario, 1 not found in the log"})
    finally:
        conn.close()
    with serve(create_app(tmp / "o.db", ui_dist=DIST)) as base:
        yield base


def test_the_merge_card_leads_to_the_report(site, browser):  # noqa: F811
    base = site
    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article.pass", has_text="Merge the cart")
        card.get_by_text("1 scenario, 1 not found in the log").wait_for()
        card.get_by_role("link", name="Read the report").click()
        report = page.get_by_role("region", name="What the builder ran")
        report.get_by_text("two codes", exact=True).wait_for()
        assert report.get_by_text("Note: with two codes").is_visible()
        assert report.get_by_text("Added a second code to the cart").is_visible()
        assert report.get_by_text("not found in the log").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0 and "task=T-2" in page.url
    finally:
        close_page(page)


DESKTOP = {"width": 1280, "height": 900}


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["390", "1280"])
def test_more_than_eight_browser_steps_are_folded_and_open_in_order(site, browser, viewport):  # noqa: F811
    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-2")
        report = page.get_by_role("region", name="What the builder ran")
        summary = report.locator("summary", has_text="Browser steps: 9")
        summary.wait_for()
        assert summary.get_by_text("1 failed", exact=True).is_visible()
        rows = report.locator(".bsteps li")
        assert not rows.first.is_visible()
        summary.click()
        texts = rows.all_inner_texts()
        assert len(texts) == 9
        assert [t.split()[0].lower() for t in texts[:4]] == ["open", "fill", "click", "picture"]
        assert LONG_PATH in texts[0]
        assert "#name" in texts[1] and "text not kept" in texts[1]
        assert "<b>Book</b>" in texts[2] and "failed" in texts[2].lower()
        assert "phone" in texts[3] and "no result" in texts[3].lower()
        assert "failed" not in texts[0].lower() and "/step-4" in texts[8]
        assert "Sam Reed" not in page.content()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["390", "1280"])
def test_eight_browser_steps_are_not_folded(site, browser, viewport):  # noqa: F811
    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-3")
        report = page.get_by_role("region", name="What the builder ran")
        report.get_by_text("Browser steps: 8").wait_for()
        assert report.locator(".bsteps li").last.is_visible() and report.locator("summary").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        close_page(page)


def test_steps_left_out_are_counted_and_said(site, browser):  # noqa: F811
    def more(route):
        got = route.fetch().json()
        got["evidence"]["browser_left_out"] = 41
        route.fulfill(json=got)

    page = browser.new_page(viewport=PHONE)
    try:
        page.route("**/acceptance/tasks/T-2", more)
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-2")
        report = page.get_by_role("region", name="What the builder ran")
        summary = report.locator("summary", has_text="Browser steps: 50")
        summary.get_by_text("1 failed of those shown").wait_for()
        summary.click()
        assert report.get_by_text("41 earlier steps are not shown.").is_visible()
    finally:
        close_page(page)


def test_a_ui_task_says_why_its_builder_had_no_browser(site, browser):  # noqa: F811
    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{site}/#/p/{DEMO_ID}/outcomes?task=T-4")
        report = page.get_by_role("region", name="What the builder ran")
        report.get_by_text(NO_BROWSER, exact=True).wait_for()
        assert report.get_by_text("Browser steps: 1").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        close_page(page)
