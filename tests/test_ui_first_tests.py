"""The test run of an existing project on main, on the project's home page: the names of the red tests where moshpit
read them, otherwise the end of the red run; a run that did not happen is never shown as passed. The runs are stored
rows, as flow/first_tests.py writes them. Checked at phone and desktop width.

Skipped when playwright, a browser or ui/dist is missing."""

import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from moshpit import db
from moshpit.flow.discovery import publish
from tests.conftest import init_repo, run_git
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
PID = "invoice-desk"
LONG = "tests/test_" + "a_rather_long_module_name_" * 4 + ".py::test_pays"
# Screenshots: the tests always run; PNGs are written only when MOSHPIT_SHOTS points at a folder.
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("first-tests")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "code")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO project (id, uid, name, repo_path, current_phase, created_at)"
                     " VALUES (?,?,?,?,'build',?)", (PID, db.new_uid(), "Invoice desk", str(repo), db.now()))
        conn.commit()
    finally:
        conn.close()
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        yield base, app, commit


def store(app, commit, outcome, *, red=None, reason=None, log="", announce=True):
    conn = db.connect(app.state.db_path)
    try:
        conn.execute("INSERT OR REPLACE INTO first_test_run (project_id, commit_sha, command, setup, outcome, reason,"
                     " runner, red_tests, log_tail, ran_at) VALUES (?,?,'npm test','npm ci',?,?,NULL,?,?,?)",
                     (PID, commit, outcome, reason, None if red is None else json.dumps(red), log,
                      "2026-12-31T10:00:00+00:00"))
        conn.commit()
    finally:
        conn.close()
    if announce:
        publish(app.state.bus, PID, "first_tests", outcome=outcome)


def clear(app):
    conn = db.connect(app.state.db_path)
    try:
        conn.execute("DELETE FROM first_test_run")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(params=[DESKTOP, PHONE], ids=["desktop", "phone"])
def home(request, server, browser):  # noqa: F811
    base, app, commit = server
    clear(app)
    page = browser.new_page(viewport=request.param)

    def open_home():
        page.goto(f"{base}/#/p/{PID}")
        page.reload()  # from the same address a goto loads nothing anew
        expect(page.get_by_role("heading", name="Invoice desk").first).to_be_visible()
        return page.get_by_role("region", name="Tests before the first task")

    yield app, commit, open_home, page
    close_page(page)


def sideways(page) -> int:
    return page.evaluate("document.scrollingElement.scrollWidth - innerWidth")


def shot(page, name):
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/{name}-{page.viewport_size['width']}.png", full_page=True)


def test_the_route_answers_404_for_a_project_that_is_not_there(server, browser):  # noqa: F811
    base, _, _ = server
    page = browser.new_page()
    try:
        answer = page.request.get(f"{base}/v1/projects/no-such-project/first-tests")
        assert answer.status == 404 and "PROJECT_NOT_FOUND" in answer.text()
    finally:
        close_page(page)


def test_the_red_tests_are_named(home):
    app, commit, open_home, page = home
    store(app, commit, "red", red=[LONG, "tests/test_tax.py::test_rounds"], log="2 failed in 1.2s", announce=False)
    card = open_home()
    expect(page.get_by_role("heading", name="Tests before the first task")).to_be_visible()
    expect(card).to_contain_text("2 tests are red on main.")
    expect(card).to_contain_text("They were red before moshpit changed anything.")
    expect(card.get_by_role("listitem")).to_have_text([LONG, "tests/test_tax.py::test_rounds"])
    expect(card.get_by_text("2 failed in 1.2s")).to_be_hidden()  # folded: the names say it
    expect(card).to_contain_text(f"npm test after npm ci, version {commit[:7]}")
    assert sideways(page) <= 0
    shot(page, "first-tests-named")


def test_more_than_five_names_are_folded(home):
    app, commit, open_home, page = home
    names = [f"tests/test_tax.py::test_rounds_{n}" for n in range(6)]
    store(app, commit, "red", red=names, log="6 failed", announce=False)
    card = open_home()
    expect(card).to_contain_text("6 tests are red on main.")
    expect(card.get_by_text(names[0])).to_be_hidden()
    expect(card.get_by_text("6 failed")).to_be_hidden()
    shot(page, "first-tests-folded")
    card.get_by_text("Red tests").click()
    expect(card.get_by_role("listitem")).to_have_text(names)


def test_all_passed_is_one_line(home):
    app, commit, open_home, page = home
    store(app, commit, "green", red=[], log="12 passed", announce=False)
    card = open_home()
    expect(card).to_have_text("All tests passed on main.")  # the whole card: no run, command or list
    shot(page, "first-tests-passed")


def test_a_red_run_without_names_shows_the_run(home):
    app, commit, open_home, page = home
    store(app, commit, "red", log="<b>1 spec failed</b>\n" + "x" * 300, announce=False)
    card = open_home()
    expect(card).to_contain_text("could not read which tests are red")
    expect(card.get_by_text("<b>1 spec failed</b>")).to_be_visible()  # the output is text, never markup
    assert sideways(page) <= 0
    shot(page, "first-tests-unnamed")


def test_a_run_that_did_not_happen_is_not_shown_as_passed(home):
    app, commit, open_home, _ = home
    store(app, commit, "not_run", reason="the sandbox is not available", announce=False)
    card = open_home()
    expect(card).to_contain_text("did not run on main, so nothing is known about them: the sandbox is not available.")
    expect(card).not_to_contain_text("passed")


def test_the_card_comes_and_changes_while_the_page_is_open(home):
    app, commit, open_home, page = home
    with page.expect_response(lambda r: r.url.endswith("/first-tests")):
        card = open_home()
    expect(card).to_have_count(0)  # nothing ran yet
    with page.expect_response(lambda r: r.url.endswith("/first-tests")):
        store(app, commit, "red", red=["tests/test_tax.py::test_rounds"])
    expect(card).to_contain_text("1 test is red on main.")
    store(app, commit, "green", red=[])
    expect(card).to_contain_text("All tests passed on main.")
