"""Reading an existing project in the product as it starts: no switch set by the test, the lead's auto start and the
dispatcher on, the pages in a browser. The readers are fakes, no model is called. Until the signature the folder stays
as it was, also after moshpit is stopped in the middle of a reading and started again.

Skipped when playwright, a browser or ui/dist is missing."""

import contextlib
import os
from pathlib import Path

import pytest

from moshpit.runs import manager
from tests.conftest import init_repo, run_git
from tests.fakes import FakeSDK
from tests.flow_env import Script
from tests.run_env import OkAdapter
from tests.test_snapshot import _checksum
from tests.test_ui_attached_page import AREAS, _many_files
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
AID = "invoice-desk"
OWN_PAGE = {"sec-fetch-site": "same-origin"}
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.fixture(autouse=True)
def _fake_tool_server(monkeypatch):
    """The fake session calls the tools itself, so it is handed them and not the SDK's server."""
    monkeypatch.setattr(manager, "build_server",
                        lambda tools, lead=False, role_id=None, done_only=False: {
                            "type": "sdk", "name": "moshpit", "tools": tools, "done_only": done_only})


def _app(data: Path, db_path: Path, held: bool, lines: bool = True, auto: bool = True):
    """The app of `moshpit serve`, with a fake session in place of a model's. `held`: no reader ever reports.
    `lines` false: the readers report and name no line. `auto` false: nothing starts by itself after the signature."""
    from moshpit.api import create_app

    app = create_app(db_path, ui_dist=DIST, lead_auto=auto, dispatch_auto=auto)
    sdk = FakeSDK()
    app.state.runs = manager.RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), app.state.gate_client,
                                data / "data", auth_check=False, idle_nudge=False)
    app.state.runs.lead_exit_hook = app.state.lead.on_lead_exit
    app.state.runs.lead_gone_hook = app.state.lead.escalate_run_ended
    app.state.runs.lead_worked_hook = app.state.lead.lead_worked
    app.state.runs.flow = app.state.flow
    app.router.on_shutdown.append(app.state.runs.stop_all)  # no process ends here to take the sessions with it
    script = Script(sdk)

    async def read(client, text, tools):
        if 'named "' not in text.split("\n")[0]:  # the join and the check of the page: nothing to change
            await tools.reading_write({"lines": []})
            return
        name = text.split('named "')[1].split('"')[0]
        if held:  # until the run is stopped: here, by the server's end
            await client._gate.wait()
            return
        area = name.rsplit("/", 1)[-1]
        await tools.reading_write({"summary": f"Area {name}.",
                                   "lines": [{"text": f"{area} is there.", "files": [f"{name}/{area}.py"]}]
                                   if lines else []})

    script.on["code-reader"] = read
    return app, script


@contextlib.contextmanager
def _served(app, browser, viewport):  # noqa: F811
    """A running app and a page on it, closed before the server stops."""
    touch = viewport["width"] < 500
    with serve(app) as base:
        ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
        page = ctx.new_page()
        try:
            yield base, page
        finally:
            close_page(page)
            ctx.close()


def _attach(base, page, folder):
    made = page.request.post(f"{base}/v1/attach", data={"name": "Invoice desk", "repo_path": str(folder)},
                             headers=OWN_PAGE)
    assert made.status == 201, made.text()


@pytest.fixture
def folder(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    repo = init_repo(tmp_path / "code")
    run_git(repo, "rm", "-q", "README.md")
    for name in AREAS:
        _many_files(repo, name, 55)
        area = name.rsplit("/", 1)[-1]
        (repo / name / f"{area}.py").write_text(f"{area} = 1\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add code")
    return repo


def _rows(app, sql, *args):
    with app.state.flow.conn() as c:
        return [tuple(r) for r in c.execute(sql, args)]


def _roles_that_ran(script):
    return {role for role, _ in script.calls}


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_has_a_project_read_and_signs(browser, folder, tmp_path, viewport):  # noqa: F811
    from playwright.sync_api import expect

    before = _checksum(folder)
    app, script = _app(tmp_path, tmp_path / "db" / "m.db", held=False)
    with _served(app, browser, viewport) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()
        page.get_by_role("link", name="Check what was read and sign").click()
        sign = page.get_by_role("button", name="Sign it")
        expect(sign).to_be_enabled()
        assert _rows(app, "SELECT name, state FROM reading_area WHERE project_id = ? AND n < 0 ORDER BY n DESC",
                     AID) == [("join", "read"), ("check", "read")]
        # what else a person can open before the signature writes nothing
        page.goto(f"{base}/#/p/{AID}")
        expect(page.get_by_text("This project is not signed yet.")).to_be_visible()
        refused = page.request.post(f"{base}/v1/projects/{AID}/sync", headers=OWN_PAGE)
        assert (refused.status, refused.json()["error"]["code"]) == (409, "PROJECT_NOT_SIGNED")
        assert _checksum(folder) == before
        assert _roles_that_ran(script) == {"code-reader"}
        page.goto(f"{base}/#/attach/{AID}/built")
        sign.click()
        page.wait_for_url(lambda url: "/built" not in url)
    assert (folder / ".moshpit").is_dir() and run_git(folder, "status", "--porcelain") == ""
    assert _rows(app, "SELECT state FROM attach WHERE id = ?", AID) == [("signed",)]


def test_a_reading_goes_on_after_a_restart_and_nothing_else_starts(browser, folder, tmp_path):  # noqa: F811
    from playwright.sync_api import expect

    before = _checksum(folder)
    db_path = tmp_path / "db" / "m.db"
    app, _ = _app(tmp_path, db_path, held=True)
    with _served(app, browser, DESKTOP) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_role("button", name="Stop and use what is read")).to_be_visible()
    app, script = _app(tmp_path, db_path, held=False)
    with _served(app, browser, DESKTOP) as (base, page):
        page.goto(f"{base}/#/attach/{AID}")
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()
        assert _roles_that_ran(script) == {"code-reader"}
    assert _checksum(folder) == before
    assert _rows(app, "SELECT DISTINCT a.role_id FROM run r JOIN agent a ON a.project_id = r.project_id AND"
                      " a.id = r.agent_id WHERE r.project_id = ?", AID) == [("reader",)]


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_skips_a_reading_that_stored_nothing(browser, folder, tmp_path, viewport):  # noqa: F811
    from playwright.sync_api import expect

    app, _ = _app(tmp_path, tmp_path / "db" / "m.db", held=True)
    with _served(app, browser, viewport) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        skip = page.get_by_role("button", name="Skip reading")
        expect(page.get_by_role("button", name="Stop and use what is read")).to_be_visible()
        expect(skip).to_have_count(0)
        page.get_by_role("button", name="Stop and use what is read").click()
        expect(skip).to_be_visible()
        expect(page.get_by_text("Nothing was read yet. Reading all areas costs about $")).to_be_visible()
        expect(page.get_by_text("What was read is kept.")).to_have_count(0)
        expect(page.get_by_text("The reading was stopped.")).to_be_visible()
        expect(page.get_by_role("button", name="Try again")).to_be_visible()
        expect(page.get_by_role("button", name="Read the rest")).to_have_count(0)
        expect(page.get_by_role("link", name="Check what was read and sign")).to_have_count(0)
        skip.click()
        page.wait_for_url(lambda url: url.endswith(f"/p/{AID}"))
    assert (folder / ".moshpit").is_dir() and run_git(folder, "status", "--porcelain") == ""
    assert _rows(app, "SELECT state FROM attach WHERE id = ?", AID) == [("skipped",)]


def test_areas_read_without_a_line_are_not_called_nothing_read(browser, folder, tmp_path):  # noqa: F811
    from playwright.sync_api import expect

    app, _ = _app(tmp_path, tmp_path / "db" / "m.db", held=False, lines=False)
    with _served(app, browser, DESKTOP) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()
        expect(page.get_by_role("heading", name="Nothing to sign")).to_be_visible()
        expect(page.get_by_role("heading", name="Nothing was read")).to_have_count(0)
        expect(page.get_by_role("button", name="Skip reading")).to_be_visible()


def _shot(page, name, viewport):
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/{name}-{viewport['width']}.png", full_page=True)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_finds_the_way_back_to_an_unsigned_project(browser, folder, tmp_path, viewport):  # noqa: F811
    from playwright.sync_api import expect

    app, _ = _app(tmp_path, tmp_path / "db" / "m.db", held=False)
    with _served(app, browser, viewport) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()

        page.goto(f"{base}/#/")
        main = page.locator("main")
        expect(main.get_by_text("Not signed yet")).to_be_visible()
        expect(main.get_by_role("button", name="Start planning")).to_have_count(0)
        _shot(page, "all-projects", viewport)
        main.get_by_role("link", name="Invoice desk").click()
        page.wait_for_url(lambda url: url.endswith(f"/attach/{AID}"))

        back = main.get_by_role("link", name="Go back to what moshpit read")
        for name in ("", "chat", "crew", "gates", "discovery"):
            page.goto(f"{base}/#/p/{AID}/{name}")
            expect(main.get_by_text("This project is not signed yet.")).to_be_visible()
            expect(back).to_be_visible()
            expect(main.get_by_role("button")).to_have_count(0)
        expect(page.get_by_role("button", name="CROWD CONTROL")).to_have_count(0)
        page.goto(f"{base}/#/p/{AID}")
        expect(back).to_be_visible()
        if viewport == PHONE:  # a phone has no top bar: the project's name still heads the page
            expect(page.locator(".ptitle")).to_have_text("Invoice desk")
            page.get_by_role("button", name="Show controls").click()
            controls = page.get_by_role("dialog", name="Controls")
            expect(controls.get_by_role("button", name="Kill the amps")).to_be_visible()
            expect(controls.get_by_role("group", name="Mode")).to_have_count(0)
            controls.get_by_role("button", name="Close controls").dispatch_event("click")
        _shot(page, "project-home", viewport)
        for name in ("notes", "audit"):  # both work before the signature: the line stands above the page
            page.goto(f"{base}/#/p/{AID}/{name}")
            expect(back).to_be_visible()
            expect(main.get_by_role("heading", level=1)).to_be_visible()
        back.click()
        page.wait_for_url(lambda url: url.endswith(f"/attach/{AID}"))

        page.get_by_role("link", name="Check what was read and sign").click()
        page.get_by_role("button", name="Sign it").click()
        page.wait_for_url(lambda url: "/built" not in url)
        page.goto(f"{base}/#/p/{AID}")
        expect(page.get_by_role("heading", name="Invoice desk").first).to_be_attached()
        expect(page.get_by_text("This project is not signed yet.")).to_have_count(0)
        page.goto(f"{base}/#/")
        expect(main.get_by_role("link", name="Invoice desk")).to_be_visible()
        expect(main.get_by_text("Not signed yet")).to_have_count(0)


def test_a_second_window_learns_of_the_signature(browser, folder, tmp_path):  # noqa: F811
    from playwright.sync_api import expect

    # no lead starts after the signature, so no event of the project tells an open page about it
    app, _ = _app(tmp_path, tmp_path / "db" / "m.db", held=False, auto=False)
    with _served(app, browser, DESKTOP) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()
        other = page.context.new_page()
        try:
            # this window hears no event of the project, as one whose stream is down: the overview is all it has
            other.route("**/v1/projects/*/events*", lambda route: route.abort())
            other.goto(f"{base}/#/p/{AID}/runs")
            line = other.get_by_text("This project is not signed yet.")
            expect(line).to_be_visible()
            other.wait_for_load_state("networkidle")  # what a page reads again just after it opens is read
            page.goto(f"{base}/#/attach/{AID}/built")
            page.get_by_role("button", name="Sign it").click()
            page.wait_for_url(lambda url: "/built" not in url)
            expect(line).to_have_count(0, timeout=60_000)  # the overview is read every 15 s
            expect(other.locator("main").get_by_role("heading", name="Runs")).to_be_visible()
            # the folder's own address, which the button of a page not read again yet opens, leads to the project
            other.goto(f"{base}/#/attach/{AID}")
            other.wait_for_url(lambda url: url.endswith(f"/p/{AID}"))
        finally:
            close_page(other)


def test_a_stopped_unsigned_project_offers_no_lead_start(browser, folder, tmp_path):  # noqa: F811
    from playwright.sync_api import expect

    app, _ = _app(tmp_path, tmp_path / "db" / "m.db", held=False)
    with _served(app, browser, DESKTOP) as (base, page):
        _attach(base, page, folder)
        page.goto(f"{base}/#/attach/{AID}")
        page.get_by_role("button", name="Read all areas").click()
        expect(page.get_by_text("3 of 3 areas read.")).to_be_visible()
        assert page.request.post(f"{base}/v1/stop-all", headers=OWN_PAGE).ok
        page.goto(f"{base}/#/p/{AID}")
        expect(page.get_by_text("Stopped by you at")).to_be_visible()
        expect(page.get_by_text("This project is not signed yet.")).to_be_visible()
        expect(page.get_by_role("button", name="Start the lead")).to_have_count(0)
        expect(page.get_by_text("start the lead")).to_have_count(0)  # nor does its text ask for one
