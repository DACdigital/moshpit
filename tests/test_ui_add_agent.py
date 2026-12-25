"""The Crew -> Add agent dialog: the Add button stays disabled until the stage name is valid, a valid submit creates
the agent and shows its card, a name the server refuses shows the server's reason and leaves the dialog open, the
dialog fits a 390 px phone, and a role whose model the page's model list does not contain shows that model as its
role default, selected, and sends no model field when it is left as it is.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import contextlib
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1440, "height": 900}
CREW = f"/p/{DEMO_ID}/crew"
CARDS = ".crewgrid .card"
NEW_NAME = "Night Owl"  # not a stage name of the template crew
FIELDS = ("#aa-role", "#aa-stage", "#aa-model", "#aa-extra")
LOCAL_MODEL = "local:x/y"  # a role model the add-agent page's model list does not contain


@contextlib.contextmanager
def _serve_crew(tmp_path, role_model=None):
    """Seed the demo project and serve the built UI. Yields (base_url, taken): taken is a stage name the crew already
    has, read from the database so the error test uses the exact stored spelling. `role_model` replaces the model of
    the first role of the crew, the one the dialog opens on.

    Tasks are set to done before the server starts, as in test_ui_crew_filter: a task left in building or review is
    work the server takes up again at boot and starts a run for, and no test here wants a run to interfere."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path, repo = tmp_path / "m.db", tmp_path / "repo"
    seed_demo(path, repo)
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        if role_model is not None:
            conn.execute("UPDATE role SET model = ? WHERE project_id = ? AND id = 'advisor'", (role_model, DEMO_ID))
        taken = conn.execute("SELECT stage_name FROM agent WHERE project_id = ? ORDER BY id LIMIT 1",
                             (DEMO_ID,)).fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}", taken
    server.should_exit = True
    t.join(timeout=10)


@pytest.fixture
def crew(tmp_path):
    with _serve_crew(tmp_path) as served:
        yield served


@pytest.fixture
def local_model_crew(tmp_path):
    """A crew whose first role runs on a local model the page's model list does not contain. Yields the base url."""
    with _serve_crew(tmp_path, LOCAL_MODEL) as (base, _taken):
        yield base


@pytest.fixture
def empty_model_crew(tmp_path):
    """A crew whose first role names no model, as a role file with `model: ''` does. Yields the base url."""
    with _serve_crew(tmp_path, "") as (base, _taken):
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


def open_crew(browser, base_url, viewport=DESKTOP):
    page = browser.new_page(viewport=viewport)
    page.goto(f"{base_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    return page


def open_dialog(page):
    """Click Add agent on the page head and wait for the dialog. Returns (page, dialog, submit)."""
    page.locator(".page-h").get_by_role("button", name="Add agent").click()
    dialog = page.get_by_role("dialog", name="Add agent")
    dialog.wait_for()
    return page, dialog, dialog.get_by_role("button", name="Add agent")


def test_the_add_button_stays_disabled_until_the_name_is_valid(crew, browser):
    from playwright.sync_api import expect

    base_url, _taken = crew
    page = open_crew(browser, base_url)
    try:
        _page, dialog, submit = open_dialog(page)
        expect(submit).to_be_disabled()  # no name yet
        dialog.locator("#aa-stage").fill("   ")  # a blank name is not a name
        expect(submit).to_be_disabled()
        dialog.locator("#aa-stage").fill(NEW_NAME)
        expect(submit).to_be_enabled()
    finally:
        page.close()


def test_a_valid_name_creates_the_agent_and_shows_its_card(crew, browser):
    from playwright.sync_api import expect

    base_url, _taken = crew
    page = open_crew(browser, base_url)
    try:
        before = page.locator(CARDS).count()
        _page, dialog, submit = open_dialog(page)
        dialog.locator("#aa-stage").fill(NEW_NAME)
        submit.click()
        expect(dialog).to_have_count(0)  # the dialog closes when the agent is created
        expect(page.locator(CARDS).filter(has_text=NEW_NAME)).to_have_count(1)
        expect(page.locator(CARDS)).to_have_count(before + 1)
    finally:
        page.close()


def test_a_name_the_server_refuses_shows_its_reason(crew, browser):
    from playwright.sync_api import expect

    base_url, taken = crew
    page = open_crew(browser, base_url)
    try:
        before = page.locator(CARDS).count()
        _page, dialog, submit = open_dialog(page)
        dialog.locator("#aa-stage").fill(taken)  # the crew already has this stage name
        submit.click()
        alert = dialog.get_by_role("alert")
        expect(alert).to_contain_text(taken)  # the server's own words: the name is already used
        expect(alert).to_contain_text("already used")
        expect(dialog).to_have_count(1)  # the dialog stays open so the name can be changed
        expect(submit).to_be_enabled()  # and tried again
        expect(page.locator(CARDS)).to_have_count(before)  # no agent was created
    finally:
        page.close()


def test_the_dialog_fits_a_390px_screen(crew, browser):
    base_url, _taken = crew
    page = open_crew(browser, base_url, PHONE)
    try:
        _page, dialog, submit = open_dialog(page)
        sw = dialog.evaluate("e => [e.scrollWidth, e.clientWidth]")  # the dialog scrolls itself; check before scrolling
        assert sw[0] <= sw[1], f"the dialog scrolls sideways: {sw}"
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert w[0] <= w[1], f"the crew page scrolls sideways with the dialog open: {w[0]} > {w[1]}"
        box = dialog.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"], box
        for sel in FIELDS:
            b = page.locator(sel).bounding_box()
            assert b is not None and b["x"] >= 0 and b["x"] + b["width"] <= PHONE["width"], (sel, b)
        submit.scroll_into_view_if_needed()  # the dialog scrolls inside itself when it is taller than the screen
        b = submit.bounding_box()
        assert b is not None and b["x"] >= 0 and b["x"] + b["width"] <= PHONE["width"], b
    finally:
        page.close()


def test_a_role_model_outside_the_list_shows_as_its_role_default(local_model_crew, browser):
    from playwright.sync_api import expect

    page = open_crew(browser, local_model_crew)
    try:
        _page, dialog, _submit = open_dialog(page)
        model = dialog.locator("#aa-model")
        expect(model.locator("option", has_text=f"{LOCAL_MODEL} (role default)")).to_have_count(1)
        expect(model).to_have_value(LOCAL_MODEL)  # the role's model is selected, not some other one
        dialog.locator("#aa-role").select_option("fetcher")  # another role behaves as before
        expect(model).to_have_value("haiku")
        expect(model.locator("option", has_text="haiku (role default)")).to_have_count(1)
    finally:
        page.close()


def test_leaving_the_role_default_sends_no_model_field(local_model_crew, browser):
    from playwright.sync_api import expect

    page = open_crew(browser, local_model_crew)
    try:
        _page, dialog, submit = open_dialog(page)
        dialog.locator("#aa-stage").fill(NEW_NAME)
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/agents")) as info:
            submit.click()
        body = info.value.post_data_json
        assert "model" not in body, f"the POST carries a model field: {body}"
        expect(dialog).to_have_count(0)  # and the agent is created
    finally:
        page.close()


def test_a_role_without_a_model_adds_no_option_and_sends_no_model(empty_model_crew, browser):
    from playwright.sync_api import expect

    page = open_crew(browser, empty_model_crew)
    try:
        _page, dialog, submit = open_dialog(page)
        expect(dialog.locator("#aa-model option")).to_have_text(["haiku", "sonnet", "opus"])
        dialog.locator("#aa-stage").fill(NEW_NAME)
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/agents")) as info:
            submit.click()
        body = info.value.post_data_json
        assert "model" not in body, f"the POST carries a model field: {body}"
        expect(dialog).to_have_count(0)
    finally:
        page.close()
