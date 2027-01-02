"""The attached-folder page with the reading switched on, at phone and desktop width: the areas with their ticks and
what reading costs, the three ways to start, the bars and the cost while it is read, the stop and "Read the rest".

No reader runs: a start press is answered in the browser, and a reading that runs is written into the database after
the server is up.

Skipped when playwright, a browser or ui/dist is missing."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from moshpit import db
from moshpit.flow import reading, reading_page
from tests.conftest import init_repo, run_git
from tests.test_ui_attached_page import AREAS, _many_files, open_attach, sideways
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
AID = "invoice-desk"
STARTS = re.compile(rf".*/v1/attach/{AID}/reading$")
T0 = 1_000_000  # page clock, in seconds


@pytest.fixture
def site(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("reading")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "code")
    run_git(repo, "rm", "-q", "README.md")
    for folder in AREAS:
        _many_files(repo, folder, 55)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add code")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                     " VALUES (?,'Invoice desk',?,'looking','main',?,'2026-12-30T00:00:00+00:00')",
                     (AID, str(repo), commit))
        conn.commit()
    finally:
        conn.close()
    app = create_app(path, ui_dist=DIST)
    app.state.reading_on = True
    with serve(app) as base:
        yield SimpleNamespace(base=base, path=path, repo=repo, commit=commit)


def _seed(site, states, reading_state="running", cost_usd=1.23):
    """A reading of the folder as stored, one state for each of its areas."""
    names = [name for name, _ in reading_page.area_names(site.repo, site.commit)]
    conn = db.connect(site.path)
    try:
        row = conn.execute("SELECT * FROM attach WHERE id = ?", (AID,)).fetchone()
        reading_page.make_project(conn, row, site.repo, None, "local")
        files = [[f"{folder}/part{n}.py" for n in range(55)] for folder in AREAS]
        reading.new_reading(conn, AID, site.commit, 10, list(zip(names, files, states, strict=True)))
        conn.execute("UPDATE reading SET state = ?", (reading_state,))
        conn.execute("UPDATE reading_area SET opened = 12 WHERE state = 'read'")
        conn.execute("INSERT INTO usage_record (project_id, uid, run_id, ts, model, cost_estimate_usd_micro,"
                     " created_at) VALUES (?,?,'A-90.1',?,'sonnet',?,?)",
                     (AID, db.new_uid(), db.now(), round(cost_usd * 1e6), db.now()))
        conn.execute("INSERT INTO reading_run (project_id, run_id, n) VALUES (?,'A-90.1',0)", (AID,))
        conn.commit()
    finally:
        conn.close()
    return names


def _is_start(request) -> bool:
    return request.method == "POST" and bool(STARTS.match(request.url))


def _caught(page) -> None:
    """Answer a start press in the browser, so no reader runs."""

    def answer(route):
        if route.request.method != "POST":
            return route.fallback()
        return route.fulfill(status=201, json={"id": AID})

    page.route(STARTS, answer)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_before_the_start_a_person_ticks_areas_and_sees_the_cost(browser, site, viewport):  # noqa: F811
    from playwright.sync_api import expect

    ctx, page = open_attach(browser, site.base, viewport, AID)
    try:
        _caught(page)
        areas = page.get_by_role("region", name="Areas of your project")
        expect(areas.get_by_role("checkbox")).to_have_count(3)
        expect(areas.get_by_text("about $2.53 to $3.32")).to_be_visible()
        expect(areas.get_by_text("costs about $1.19 to $1.60")).to_be_visible()
        expect(page.get_by_role("button", name="Skip reading")).to_be_visible()
        assert sideways(page) <= 0

        areas.get_by_role("checkbox").first.uncheck()
        expect(areas.get_by_text("about $2.01 to $2.61")).to_be_visible()
        areas.get_by_role("spinbutton").fill("4")
        with page.expect_request(_is_start) as ticked:
            areas.get_by_role("button", name="Read the ticked areas").click()
        with page.expect_request(_is_start) as quick:
            areas.get_by_role("button", name="Quick look").click()
        body = ticked.value.post_data_json
        assert len(body["areas"]) == 2 and body["limit_usd"] == 4
        assert quick.value.post_data_json == {"quick": True, "limit_usd": 4}

        for box in areas.get_by_role("checkbox").all()[1:]:
            box.uncheck()
        expect(areas.get_by_role("button", name="Read the ticked areas")).to_be_disabled()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_running_reading_shows_each_area_and_can_be_stopped(browser, site, viewport):  # noqa: F811
    from playwright.sync_api import expect

    ctx, page = open_attach(browser, site.base, viewport, AID)
    try:
        expect(page.get_by_role("heading", name="Your project", exact=True)).to_be_visible()
        _seed(site, ["read", "reading", "waiting"])
        page.reload()
        progress = page.get_by_role("region", name="Reading by area")
        expect(page.get_by_role("heading", name="Reading your project")).to_be_visible()
        for word in ("Read", "Reading", "Waiting"):
            expect(progress.get_by_role("listitem").get_by_text(word, exact=True)).to_have_count(1)
        expect(progress.get_by_text("Opened 12 of 55")).to_be_visible()
        expect(progress.get_by_role("status")).to_contain_text("1 of 3 areas read.")
        expect(progress.get_by_text("Cost so far: $1.23")).to_be_visible()
        expect(page.get_by_role("heading", name="While you wait")).to_be_visible()
        expect(page.get_by_role("button", name="Skip reading")).to_have_count(0)
        assert sideways(page) <= 0

        progress.get_by_role("button", name="Stop and use what is read").click()
        expect(progress.get_by_text("What was read is kept.")).to_be_visible()
        expect(progress.get_by_role("listitem").get_by_text("Not read", exact=True)).to_have_count(2)
        expect(progress.get_by_text("Reading the rest costs about $2.01 to $2.61")).to_be_visible()

        _caught(page)
        progress.get_by_role("spinbutton").fill("4")
        with page.expect_request(_is_start) as rest:
            progress.get_by_role("button", name="Read the rest").click()
        # the box is the total; 1.23 of it is spent
        assert rest.value.post_data_json == {"limit_usd": pytest.approx(2.77)}
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_limit_of_reading_the_rest_is_the_total(browser, site, viewport):  # noqa: F811
    from playwright.sync_api import expect

    _seed(site, ["read", "not_read", "not_read"], "stopped")
    conn = db.connect(site.path)
    try:
        conn.execute("UPDATE reading SET limit_usd_micro = 3000000")
        conn.commit()
    finally:
        conn.close()
    ctx, page = open_attach(browser, site.base, viewport, AID)
    try:
        _caught(page)
        progress = page.get_by_role("region", name="Reading by area")
        box = progress.get_by_role("spinbutton", name="Start no new reader after a total of $")
        expect(box).to_have_value("3")
        box.fill("1")  # under the 1.23 already spent: no reader could start
        expect(progress.get_by_role("button", name="Read the rest")).to_be_disabled()
        expect(progress.get_by_text("$1.23 is already spent")).to_be_visible()
        box.fill("3")
        with page.expect_request(_is_start) as rest:
            progress.get_by_role("button", name="Read the rest").click()
        assert rest.value.post_data_json == {"limit_usd": pytest.approx(1.77)}
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_can_still_skip_when_the_first_start_failed(browser, site, viewport):  # noqa: F811
    from playwright.sync_api import expect

    conn = db.connect(site.path)
    try:  # as a start that failed leaves it: the project's rows, no reading
        row = conn.execute("SELECT * FROM attach WHERE id = ?", (AID,)).fetchone()
        reading_page.make_project(conn, row, site.repo, None, "local")
    finally:
        conn.close()
    ctx, page = open_attach(browser, site.base, viewport, AID)
    try:
        expect(page.get_by_role("region", name="Areas of your project")).to_be_visible()
        page.get_by_role("button", name="Skip reading").click()
        expect(page).to_have_url(f"{site.base}/#/p/{AID}/where-next")
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_top_bar_counts_the_readers_without_waiting_for_its_own_look(browser, site, viewport):  # noqa: F811
    """The page is not a project's, so the bar gets no events there. The page's clock is held, so the bar's own
    look every 15 s cannot be what brings a new count."""
    from playwright.sync_api import expect

    _seed(site, ["read", "reading", "waiting"])
    now = {"running": 0}

    def overview(route):
        body = route.fetch().json()
        for project in body["projects"]:
            project["agents_running"] = now["running"]
        route.fulfill(json=body)

    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    try:
        page.route("**/v1/overview", overview)
        _caught(page)
        page.clock.install(time=T0)
        page.goto(f"{site.base}/#/attach/{AID}")
        progress = page.get_by_role("region", name="Reading by area")
        expect(progress).to_be_visible()
        # just ahead of the page's own time, which ran on during the load; a longer jump would fire the bar's own look
        page.clock.pause_at(page.evaluate("Date.now()") / 1000 + 2)

        def bar(count):
            return page.get_by_text(re.compile(rf"^{count} running")).filter(visible=True).first

        expect(bar(0)).to_be_visible()
        now["running"] = 2
        page.clock.run_for(2000)  # the page's own look at the reading
        expect(bar(2)).to_be_visible()

        now["running"] = 0
        progress.get_by_role("button", name="Stop and use what is read").click()
        expect(bar(0)).to_be_visible()

        now["running"] = 1
        progress.get_by_role("button", name="Read the rest").click()
        expect(bar(1)).to_be_visible()
    finally:
        close_page(page)
        ctx.close()
