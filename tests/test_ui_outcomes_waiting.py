"""The Outcomes screens say why the scenarios of an item are not being written. Skipped without playwright, a browser or
ui/dist."""


import pytest

from moshpit import audit, db
from moshpit.flow import acceptance
from tests.test_ui_mobile import DIST, PHONE, browser, open_page  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import WAIT_S


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("outcomes")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        acceptance.claim(conn, DEMO_ID, "R-1")  # writing
        audit.record(conn, DEMO_ID, "scenarios not started", "scenarios", "R-1",
                     {"code": "UNKNOWN_MCP_SERVER", "gave_up": True}, actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(tmp / "o.db", ui_dist=DIST)) as base:
        yield base


@pytest.mark.parametrize("path", ["outcomes", "outcomes/R-1"])
def test_the_item_says_why_its_scenarios_are_not_written(browser, base_url, path):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/{path}", PHONE)
    try:
        shown = page.locator("main.content").inner_text()
        why = "could not be started (UNKNOWN_MCP_SERVER)"
        assert why in shown  # the row shows the warning too, minus the wording of the button it does not have
        assert "is writing" not in shown  # nobody is writing them
        assert ("not written yet" in shown) == ("/" in path)  # the item page keeps the status sentence; the row shows the warning instead
    finally:
        ctx.close()


def test_try_again_is_on_the_item(browser, base_url):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/outcomes/R-1", PHONE)
    try:
        button = page.get_by_role("button", name="Try again")
        assert button.is_visible() and button.bounding_box()["height"] >= 40
    finally:
        ctx.close()


@pytest.mark.parametrize(("warning", "status"), [
    pytest.param("The acceptance tests of R-1 never ran: the builder tasks ended before they could.",
                 "Tests written.", id="never-ran"),
    pytest.param(None, "Tests written; each build runs them.", id="no-warning"),
])
def test_the_item_does_not_say_each_build_runs_tests_that_never_ran(browser, base_url, warning, status):
    view = {"warning": warning, "item_id": "R-1", "status": "approved", "path": None, "uncovered": [],
            "no_criteria": False, "note": None, "approval_id": None, "test_task_id": "T-1",
            "test_task_status": "done", "scenarios": [], "totals": {"pass": 0, "fail": 0, "not_run": 0}}
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.route("**/acceptance/items/R-1", lambda route: route.fulfill(json=view))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/outcomes/R-1")
        content = page.locator("main.content")
        content.get_by_text("Tests written").wait_for()
        assert content.get_by_text("Tests written").inner_text() == status
        assert content.get_by_text("never ran").count() == (1 if warning else 0)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("status", ["not-run", "fail"])
def test_a_scenario_that_did_not_pass_says_why(browser, base_url, status):
    why = "no test result at: desktop"
    scenario = {"id": "S1", "title": "Add", "given": "a", "when": "b", "then": "c", "covers": [], "status": status,
                "run": "r", "ran_at": "2026-01-01T10:00:00Z", "message": why, "task_id": "T-1",
                "evidence": {"screenshot": [], "video": [], "trace": []}, "by_viewport": {}}
    view = {"warning": None, "item_id": "R-1", "status": "approved", "path": None, "uncovered": [], "no_criteria": False,
            "note": None, "approval_id": None, "test_task_id": "T-1", "test_task_status": "done",
            "scenarios": [scenario], "totals": {"pass": 0, "fail": 0, "not_run": 1}}
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.route("**/acceptance/items/R-1", lambda route: route.fulfill(json=view))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/outcomes/R-1")
        page.locator("main.content article.scenario").get_by_text(why).wait_for(timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
    finally:
        close_page(page)
        ctx.close()


NO_FILES = {"screenshot": [], "video": [], "trace": []}


@pytest.mark.parametrize(("evidence", "by_viewport", "said"), [
    pytest.param({**NO_FILES, "screenshot": ["/a.png"]}, {}, 1, id="screenshot"),
    pytest.param({**NO_FILES, "video": ["/a.webm"]}, {}, 1, id="video"),
    pytest.param({**NO_FILES, "screenshot": ["/p.png", "/d.png"]},  # the backend puts every file in evidence and groups the same ones
                 {"phone": {**NO_FILES, "screenshot": ["/p.png"]},
                  "desktop": {**NO_FILES, "screenshot": ["/d.png"]}}, 1, id="by-viewport"),
    pytest.param({**NO_FILES, "trace": ["/t.zip"]}, {}, 0, id="trace-only"),
    pytest.param(NO_FILES, {}, 0, id="nothing"),
])
def test_a_picture_from_the_tests_is_named_as_theirs(browser, base_url, evidence, by_viewport, said):
    scenario = {"id": "S1", "title": "Add", "given": "a", "when": "b", "then": "c", "covers": [], "status": "pass",
                "run": "r", "ran_at": None, "message": None, "task_id": None,
                "evidence": evidence, "by_viewport": by_viewport}
    view = {"warning": None, "item_id": "R-1", "status": "approved", "path": None, "uncovered": [], "no_criteria": False,
            "note": None, "approval_id": None, "test_task_id": "T-1", "test_task_status": "done",
            "scenarios": [scenario], "totals": {"pass": 1, "fail": 0, "not_run": 0}}
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.route("**/acceptance/items/R-1", lambda route: route.fulfill(json=view))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/outcomes/R-1")
        card = page.locator("main.content article.scenario")
        card.wait_for(timeout=WAIT_S * 1000)
        assert card.get_by_text("From the project's tests").count() == said
        assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["width"]
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize(("status", "said", "mark"), [
    pytest.param("fail", "From the project's tests: 1 picture, failed", 1, id="fail"),
    pytest.param("not-run", "From the project's tests: 1 picture, not run", 0, id="not-run"),
])
def test_the_folded_tests_line_names_the_status_and_marks_a_fail(browser, base_url, status, said, mark):
    scenario = {"id": "S1", "title": "Add", "given": "a", "when": "b", "then": "c", "covers": [], "status": status,
                "run": "r", "ran_at": None, "message": None, "task_id": None,
                "evidence": {"screenshot": ["/a.png"], "video": [], "trace": []}, "by_viewport": {}}
    view = {"warning": None, "item_id": "R-1", "status": "approved", "path": None, "uncovered": [],
            "no_criteria": False, "note": None, "approval_id": None, "test_task_id": "T-1",
            "test_task_status": "done", "scenarios": [scenario],
            "totals": {"pass": 0, "fail": 1 if status == "fail" else 0, "not_run": 1 if status == "not-run" else 0}}
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.route("**/acceptance/items/R-1", lambda route: route.fulfill(json=view))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/outcomes/R-1")
        card = page.locator("main.content article.scenario")
        card.wait_for(timeout=WAIT_S * 1000)
        summary = card.locator("details.scn summary")
        summary.wait_for(timeout=WAIT_S * 1000)
        assert card.get_by_text(said).count() == 1
        assert summary.get_by_text("fail", exact=True).count() == mark, "the folded line carries the fail mark"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize(("evidence", "said"), [
    pytest.param({"screenshot": ["/p.png", "/d.png"], "video": ["/v.webm"], "trace": []},
                 "From the project's tests: 2 pictures, 1 video, passed", id="pictures-and-video"),
    pytest.param({"screenshot": [], "video": ["/v.webm"], "trace": []},
                 "From the project's tests: 1 video, passed", id="video-only"),
])
def test_the_folded_tests_line_counts_pictures_and_videos_apart(browser, base_url, evidence, said):
    scenario = {"id": "S1", "title": "Add", "given": "a", "when": "b", "then": "c", "covers": [], "status": "pass",
                "run": "r", "ran_at": None, "message": None, "task_id": None,
                "evidence": evidence, "by_viewport": {}}
    view = {"warning": None, "item_id": "R-1", "status": "approved", "path": None, "uncovered": [], "no_criteria": False,
            "note": None, "approval_id": None, "test_task_id": "T-1", "test_task_status": "done",
            "scenarios": [scenario], "totals": {"pass": 1, "fail": 0, "not_run": 0}}
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.route("**/acceptance/items/R-1", lambda route: route.fulfill(json=view))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/outcomes/R-1")
        card = page.locator("main.content article.scenario")
        card.wait_for(timeout=WAIT_S * 1000)
        assert card.get_by_text(said).count() == 1, "videos are not counted as pictures, a zero part is left out"
        assert card.get_by_text("Agents write those tests, so a picture or video here can show anything.").count() == 1
    finally:
        close_page(page)
        ctx.close()
