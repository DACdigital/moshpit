"""A click on a crew card shows the agent's configuration and prompt, read only, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
from pathlib import Path

import pytest

from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
PLANTED = "<img src=x onerror=alert(1)> sk-FAKE0000000000"


@pytest.fixture
def base(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit import db
    from moshpit.api import create_app
    from moshpit.sync import sync_project

    path, repo = tmp_path / "m.db", tmp_path / "repo"
    seed_demo(path, repo)
    f = repo / ".moshpit" / "agents" / "A-05.md"
    f.write_text(f"{f.read_text()}\n{PLANTED}\n")
    conn = db.connect(path)
    try:
        sync_project(conn, repo)
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST), join_timeout=10) as base:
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
            b = p.chromium.launch(executable_path=chrome)
        yield b
        b.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_card_opens_the_configuration_and_prompt(base, browser, viewport):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=viewport)
    try:
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        page.goto(f"{base}/#/p/{DEMO_ID}/crew")
        card = page.locator(".crewgrid .card", has_text="A-05")
        card.click(position={"x": 30, "y": 30})  # on the avatar, not on the name
        dialog = page.get_by_role("dialog")
        for text in ("Backend developer", "Claude seat", "Tools allowed", "Added by moshpit in a task folder", "Sessions per task", "Last session"):
            expect(dialog).to_contain_text(text)
        dialog.locator("summary", has_text="Extra instructions").click()
        shown = dialog.locator("details[open] pre")
        expect(shown).to_contain_text("<img src=x onerror=alert(1)> <secret>")  # plain text, the key hidden
        expect(dialog.locator("img[src=x]")).to_have_count(0)
        assert not dialogs
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
    finally:
        page.close()


def test_no_extra_instructions_says_so(base, browser):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/crew")
        page.locator(".crewgrid .card", has_text="A-02").click(position={"x": 30, "y": 30})
        dialog = page.get_by_role("dialog")
        dialog.locator("summary", has_text="Extra instructions").click()
        expect(dialog.locator("details[open] pre")).to_have_text(
            "(empty: this agent has only its role text and the rules)")
        expect(dialog.get_by_role("button", name="Extra instructions", exact=True)).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_model_is_changed_from_the_agent_page(base, browser, viewport):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/crew")
        page.locator(".crewgrid .card", has_text="A-06").click(position={"x": 30, "y": 30})
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name="Change", exact=True).click()
        save = dialog.get_by_role("button", name="Save", exact=True)
        expect(save).to_be_disabled()  # nothing chosen yet
        dialog.get_by_label("New model").select_option("opus")
        note = dialog.get_by_text("Used from the next run on. A run in progress keeps the old model.", exact=True)
        cancel = dialog.get_by_role("button", name="Cancel", exact=True)
        select, label = dialog.get_by_label("New model"), dialog.locator("dt", has_text="Model")
        assert abs(save.bounding_box()["y"] - cancel.bounding_box()["y"]) < 2  # side by side
        assert note.bounding_box()["y"] - (save.bounding_box()["y"] + save.bounding_box()["height"]) >= 8
        if viewport is PHONE:  # under the label, over the full width
            assert select.bounding_box()["y"] > label.bounding_box()["y"] + label.bounding_box()["height"] - 1
            assert abs(select.bounding_box()["x"] - label.bounding_box()["x"]) < 2
            assert note.bounding_box()["width"] > 280
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
        save.click()
        expect(dialog.get_by_label("New model")).to_have_count(0)
        expect(dialog.locator("dd", has=page.get_by_role("button", name="Change", exact=True))).to_contain_text("opus")
        dialog.get_by_role("button", name="Change", exact=True).click()
        dialog.get_by_label("New model").select_option("")  # back to the role's model
        save.click()
        expect(dialog.locator("dd", has=page.get_by_role("button", name="Change", exact=True))).to_contain_text("sonnet")
    finally:
        page.close()


def opened(page, base, agent="A-06"):
    page.goto(f"{base}/#/p/{DEMO_ID}/crew")
    page.locator(".crewgrid .card", has_text=agent).click(position={"x": 30, "y": 30})
    return page.get_by_role("dialog")


def test_a_refused_model_change_says_why(base, browser):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=DESKTOP)
    try:
        dialog = opened(page, base, "A-05")  # its file has a change that is not committed (see `base`)
        dialog.get_by_role("button", name="Change", exact=True).click()
        dialog.get_by_label("New model").select_option("opus")
        dialog.get_by_role("button", name="Save", exact=True).click()
        expect(dialog.get_by_role("alert")).to_contain_text("changes that are not committed")
        expect(dialog.get_by_label("New model")).to_have_value("opus")
    finally:
        page.close()


def test_the_choice_waits_while_the_change_is_on_its_way(base, browser):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=DESKTOP)
    try:
        held = []
        page.route("**/agents/A-06/model", held.append)
        dialog = opened(page, base)
        dialog.get_by_role("button", name="Change", exact=True).click()
        dialog.get_by_label("New model").select_option("opus")
        with page.expect_request("**/agents/A-06/model"):
            dialog.get_by_role("button", name="Save", exact=True).click()
        for control in (dialog.get_by_label("New model"), dialog.get_by_role("button", name="Save", exact=True),
                        dialog.get_by_role("button", name="Cancel", exact=True)):
            expect(control).to_be_disabled()
        held[0].continue_()
        expect(dialog.get_by_label("New model")).to_have_count(0)
    finally:
        close_page(page)


def test_a_retired_agent_has_no_model_to_change(base, browser):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=DESKTOP)
    try:
        page.route("**/agents/A-06", lambda r: r.fulfill(json={**r.fetch().json(), "status": "retired"}))
        dialog = opened(page, base)
        expect(dialog).to_contain_text("retired")
        expect(dialog).to_contain_text("sonnet")
        expect(dialog.get_by_role("button", name="Change", exact=True)).to_have_count(0)
    finally:
        close_page(page)
