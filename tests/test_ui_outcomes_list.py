"""The Outcomes list says what is true: a row whose API answer has a warning shows that warning and not a
status that contradicts it, a row never repeats the wording of a button the list does not have, a project with
scenarios off shows only the off note, and an enabled empty project looks as before. Skipped without
playwright, a browser or ui/dist."""

import json

import pytest

from moshpit import db
from tests.test_ui_mobile import DIST, PHONE, browser, open_page  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DESKTOP = {"width": 1280, "height": 900}
OFF = "off-shop"       # acceptance: false in its repo file, no scenario sets
PLAIN = "plain-shop"   # no repo file (acceptance on by default), no scenario sets
SCENARIOS = [{"id": "S1", "title": "The cart totals", "covers": [1],
              "given": "a shop", "when": "an order runs", "then": "the totals pass"}]
WARNINGS = [  # item, audit action, audit detail, the warning the API sends for the writing item
    ("R-3", "po-agent gave up", {"restarts": 3}, "The PO agent was restarted 3 times and saved no scenarios."),
    ("R-4", "scenarios not started", {"code": "POOL_EMPTY", "gave_up": True},
     "The PO agent could not be started (POOL_EMPTY)."),
]


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("outcomes-list")
    seed_demo(tmp / "o.db", tmp / "repo")
    # The on/off of acceptance is read from each project's repo file, so the two extra projects need one each.
    (tmp / "repo-off" / ".moshpit").mkdir(parents=True)
    (tmp / "repo-off" / ".moshpit" / "project.yaml").write_text("acceptance: false\n")
    (tmp / "repo-plain").mkdir()
    conn = db.connect(tmp / "o.db")
    try:
        for pid, name, repo in ((OFF, "Shop with scenarios off", "repo-off"), (PLAIN, "Plain shop", "repo-plain")):
            conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?,?,?,?,?)",
                         (pid, db.new_uid(), name, str(tmp / repo), db.now()))
        # One finished task for R-1: the test task itself, so the API says the tests never ran.
        conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, status, branch,"
                     " created_by, created_at) VALUES (?,?,?,?, 'build', 'Tests for R-1', 'done', 'task/T-9', 'A-01', ?)",
                     (DEMO_ID, "T-9", db.new_uid(), "R-1", db.now()))
        for item, status, test_task in (("R-1", "approved", "T-9"), ("R-2", "review", None)):
            conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, uncovered, no_criteria,"
                         " note, path, approval_id, test_task_id, exempt, updated_at)"
                         " VALUES (?,?,?,?, '[]', 0, NULL, NULL, NULL, ?, '[]', ?)",
                         (DEMO_ID, item, status, json.dumps(SCENARIOS), test_task, db.now()))
        # Writing items whose API warning ends with "Press Try again.", a button the list does not have.
        for item, action, detail, _ in WARNINGS:
            conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, uncovered, no_criteria,"
                         " note, path, approval_id, test_task_id, exempt, updated_at)"
                         " VALUES (?,?,?,?, '[]', 0, NULL, NULL, NULL, ?, '[]', ?)",
                         (DEMO_ID, item, "writing", "[]", None, db.now()))
            conn.execute("INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type,"
                         " object_id, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (db.new_uid(), DEMO_ID, db.now(), "moshpit", "moshpit", action, "scenarios", item,
                          json.dumps(detail), db.now()))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(tmp / "o.db", ui_dist=DIST)) as url:
        yield url


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_row_with_a_warning_shows_the_warning(browser, base_url, viewport):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/outcomes", viewport)
    try:
        shown = page.locator("main.content").inner_text()
        assert "The acceptance tests of R-1 never ran" in shown  # the warning of the API answer, on the row
        assert "Tests written; each build runs them." not in shown  # not the status that contradicts it
        assert "The scenarios wait for your approval." in shown  # a row without a warning keeps its status
    finally:
        ctx.close()


@pytest.mark.parametrize("row", WARNINGS, ids=["restarted", "could-not-start"])
@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_writing_row_shows_its_warning_without_the_button_wording(browser, base_url, viewport, row):
    item, _, _, why = row  # the table also carries the audit action and detail the fixture inserts
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/outcomes", viewport)
    try:
        shown = page.locator("main.content").inner_text()
        assert why in shown  # the warning of the API answer, on the row
        assert "Press Try again." not in shown  # the list has no such button; the item page is one tap away
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_scenarios_off_shows_only_the_off_note(browser, base_url, viewport):
    ctx, page = open_page(browser, base_url, f"/p/{OFF}/outcomes", viewport)
    try:
        shown = page.locator("main.content").inner_text()
        assert "Acceptance scenarios are off for this project (acceptance: false)." in shown
        assert "No scenarios yet" not in shown  # only the off text, not the "no scenarios" empty state too
        assert "When a spec is approved" not in shown
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_an_enabled_empty_project_looks_as_before(browser, base_url, viewport):
    ctx, page = open_page(browser, base_url, f"/p/{PLAIN}/outcomes", viewport)
    try:
        shown = page.locator("main.content").inner_text()
        assert "No scenarios yet" in shown and "When a spec is approved" in shown
        assert "are off for this project" not in shown
    finally:
        ctx.close()
