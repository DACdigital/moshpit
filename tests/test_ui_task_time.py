"""The time of one task on its page, on a phone and on a desktop: still open, and with no data.

Skipped when playwright, a browser or ui/dist is missing."""

from datetime import UTC, datetime, timedelta

import pytest

from moshpit import db
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.test_ui_time_page import SIZES
from tests.ui_demo import DEMO_ID, add_events, seed_demo
from tests.ui_server import serve


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("tasktime")
    seed_demo(tmp / "m.db", tmp / "repo")
    c = db.connect(tmp / "m.db")
    c.execute("DELETE FROM run WHERE project_id = ?", (DEMO_ID,))
    ids = [r["id"] for r in c.execute("SELECT id FROM task WHERE project_id = ? ORDER BY id LIMIT 2", (DEMO_ID,))]
    c.execute("UPDATE task SET status = 'building' WHERE project_id = ? AND id IN (?, ?)", (DEMO_ID, *ids))
    start = datetime.now(UTC) - timedelta(hours=5)
    c.execute("INSERT INTO run (project_id, id, uid, agent_id, task_id, mode, status, exit_reason, started_at, ended_at,"
              " created_at) VALUES (?, 'B.1', 'B.1', 'A-05', ?, 'build', 'finished', 'completed', ?, ?, ?)",
              (DEMO_ID, ids[0], start.isoformat(), (start + timedelta(minutes=90)).isoformat(), start.isoformat()))
    add_events(c, "B.1", start, start + timedelta(minutes=90))
    c.commit()
    c.close()
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base, ids


def rows(page):
    return dict(page.locator("table[aria-label='Task time'] tbody tr").evaluate_all(
        "rs => rs.map(r => [r.cells[0].textContent, r.cells[1].textContent])"))


@pytest.mark.parametrize("size", list(SIZES))
def test_the_task_page_shows_where_its_time_went(browser, base_url, size):  # noqa: F811
    base, (open_task, empty_task) = base_url
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}#/p/{DEMO_ID}/runs")
        page.get_by_role("link", name=open_task, exact=True).first.click()  # one link for each run of the task
        page.wait_for_selector("text=Since the start, still open: 5 h")
        got = rows(page)
        assert (got["Building"], got["Waiting for review"], got["Crew paused"]) == ("1 h 30 min", "0 s", "0 s")
        assert got["Not known"] == "3 h 30 min"
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        page.goto(f"{base}#/p/{DEMO_ID}/outcomes?task={empty_task}")
        page.wait_for_selector("text=No run of this task is recorded.")
        assert set(rows(page).values()) == {"not known"}
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        ctx.close()
