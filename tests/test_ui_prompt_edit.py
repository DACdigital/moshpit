"""A person edits a role text in Crew, the next run gets it, and going back brings the old text back. On a phone and on
a desktop, on the real server with a fake agent SDK.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
import shutil
from pathlib import Path

import httpx
import pytest

from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunManager
from tests.conftest import run_git
from tests.fakes import FakeSDK
from tests.run_env import FakeGate, OkAdapter
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import WAIT_S, until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SIZES = [{"width": 390, "height": 844}, {"width": 1280, "height": 900}]
ROLE_FILE = ".moshpit/roles/backend-dev.md"
# The editor's one GET of a prompt view (ui/src/api.ts promptPath). The `/preview` POST ends in another segment.
# The save PUT has this same path, but none is sent while the editor opens.
PROMPT_VIEW = re.compile(r"/v1/projects/demo/prompts/(role|agent)/[^/?]+$")


class Site:
    def __init__(self, url, repo, sdk):
        self.url, self.repo, self.sdk = url, repo, sdk
        # the usual wait (tests/waiting.py): httpx gives up after 5 s by default, and a loaded machine can need longer
        self.http = httpx.Client(base_url=url, headers={"origin": url}, timeout=WAIT_S)

    def save(self, text, reason):
        url = "/v1/projects/demo/prompts/role/backend-dev"
        base = self.http.get(url).json()["base"]
        r = self.http.put(url, json={"text": text, "base": base, "reason": reason})
        assert r.status_code == 200, r.text

    def next_prompt(self, agent):
        """The system prompt text the next run of `agent` gets."""
        before = len(self.sdk.clients)
        task = self.http.post("/v1/projects/demo/tasks", json={"title": "Add add()"}).json()["id"]
        r = self.http.post("/v1/projects/demo/runs", json={"agent_id": agent, "task_id": task})
        assert r.status_code == 201, r.text
        until(lambda: len(self.sdk.clients) > before, "the worker client")
        return self.sdk.clients[-1].options.system_prompt["append"]


@pytest.fixture
def site(tmp_path, repo, monkeypatch):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app, sdk = create_app(tmp_path / "db" / "m.db", ui_dist=DIST), FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), FakeGate(), tmp_path / "data",
                                auth_check=False, idle_nudge=False)
    app.state.runs.flow = app.state.flow
    with serve(app, join_timeout=10) as base:
        site = Site(base, repo, sdk)
        site.app = app
        assert site.http.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        # a second agent of the role: each run in a test has its own agent, and both get the role text
        r = site.http.post("/v1/projects/demo/agents", json={"role": "backend-dev", "stage_name": "Second Sue"})
        assert r.status_code == 201, r.text
        site.second = r.json()["id"]
        yield site
        site.http.close()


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


@pytest.fixture(params=SIZES, ids=["phone", "desktop"])
def page(browser, request):
    page = browser.new_page(viewport=request.param)
    yield page
    close_page(page)


def open_editor(page, site, button="Edit the role text"):
    """Open the prompt editor and wait for the text it shows.

    The editor draws `<Loading/>` until its GET of the prompt view comes back, and the notice, the text field, the
    difference and the versions are all drawn from that one answer. Waiting for the response is what lets every
    assertion after this call read an answer that is there; watching for the notice instead only measures how long
    the server took to answer it."""
    page.goto(f"{site.url}/#/p/demo/crew")
    page.locator(".crewgrid .card", has_text="A-05").click(position={"x": 30, "y": 30})
    dialog = page.get_by_role("dialog")
    with page.expect_response(PROMPT_VIEW) as loaded:
        dialog.get_by_role("button", name=button).click()
    loaded.value.finished()  # the whole answer, not only the bytes that arrived first
    return dialog


def fits(page, dialog):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") \
        and dialog.evaluate("d => d.scrollWidth <= d.clientWidth")


def test_edit_the_role_text_then_go_back(site, page):
    from playwright.sync_api import expect

    dialog = open_editor(page, site)
    expect(dialog).to_contain_text("Garage Gus (A-05), Second Sue")
    expect(dialog).to_contain_text("from the next run")
    field = dialog.get_by_label("Role text")
    old = field.input_value()
    assert old.startswith("You are the backend developer")
    expect(field).to_be_focused()
    expect(dialog.get_by_role("button", name="Show the difference")).to_be_disabled()  # nothing typed yet
    field.fill("Play the riff.\n<b>Loud</b>")
    dialog.get_by_role("button", name="Show the difference").click()
    expect(dialog.locator("pre.diff .add")).to_have_text(["+Play the riff.\n", "+<b>Loud</b>\n"])  # text, never HTML
    expect(dialog.locator("pre.diff .del").first).to_contain_text("-You are the backend developer")
    expect(dialog.get_by_role("button", name="Say why to save")).to_be_disabled()
    expect(field).to_be_focused()  # the button that was clicked is off now
    dialog.get_by_label("Why this change").fill("louder")
    assert fits(page, dialog)
    assert dialog.locator("pre.diff").evaluate("d => d.scrollWidth <= d.clientWidth")  # long lines wrap
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog.get_by_role("status")).to_contain_text("Saved")
    expect(dialog.get_by_role("status")).to_be_in_viewport()
    expect(dialog.locator(".versions li").first).to_contain_text("louder")
    assert "Play the riff." in site.next_prompt("A-05")
    dialog.get_by_role("button", name="Back to the configuration").click()
    dialog.get_by_text("Role file", exact=True).click()
    expect(dialog.locator("details[open] pre")).to_contain_text("Play the riff.")  # the configuration was loaded again
    dialog.get_by_role("button", name="Edit the role text").click()

    dialog.get_by_role("button", name="Go back to this text").click()  # one click: the old text and its difference
    expect(field).to_have_value(old)
    expect(field).to_be_focused()
    expect(dialog.locator("pre.diff .del").first).to_have_text("-Play the riff.\n")
    expect(dialog.locator("pre.diff")).to_be_in_viewport()  # it is above the button that was clicked
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog.locator(".versions li").first).to_contain_text("Back to version")
    assert old in site.next_prompt(site.second)
    assert len(run_git(site.repo, "log", "--format=%H", "--", ROLE_FILE).splitlines()) == 3
    dialog.get_by_role("button", name="Back to the configuration").click()
    dialog.get_by_text("Role file", exact=True).click()
    expect(dialog.locator("details[open] pre")).to_contain_text("You are the backend developer")


def test_text_typed_after_the_difference_needs_a_new_one(site, page):
    from playwright.sync_api import expect

    dialog = open_editor(page, site)
    field, save = dialog.get_by_label("Role text"), dialog.get_by_role("button", name="Save", exact=True)
    field.fill("Shown text.")
    dialog.get_by_label("Why this change").fill("louder")
    dialog.get_by_role("button", name="Show the difference").click()
    expect(save).to_be_enabled()
    field.fill("Text never shown.")
    expect(save).to_have_count(0)
    expect(dialog.locator("pre.diff")).to_have_count(0)
    dialog.get_by_role("button", name="Show the difference").click()
    expect(dialog.locator("pre.diff .add")).to_have_text(["+Text never shown.\n"])


def test_every_answer_is_in_view_where_the_person_clicked(site, page):
    """With a long text and many versions the answer is far from the button."""
    from playwright.sync_api import expect

    long = "\n".join(f"Rule {n}." for n in range(60))
    for n in range(10):
        site.save(f"Version {n}.\n{long}", f"try {n}")
    f = site.repo / ROLE_FILE
    f.write_text(f.read_text() + "Outside line.\n")
    run_git(site.repo, "commit", "-q", "-m", "outside", "--", ROLE_FILE)
    dialog = open_editor(page, site)
    again = dialog.get_by_role("button", name="Save this text again")
    expect(again).to_be_visible()
    committed = f.read_text()
    f.write_text(committed + "half done\n")  # every call is refused from now on
    oldest = dialog.get_by_role("button", name="Go back to this text").last
    error = dialog.locator(".errbox")
    for button in (again, dialog.get_by_role("button", name="Use the moshpit template text"), oldest):
        button.click()
        expect(button).to_be_enabled()  # the answer is here
        expect(error).to_contain_text("not committed")
        expect(error).to_be_in_viewport()
    f.write_text(committed)
    oldest.click()
    expect(dialog.locator("pre.diff")).to_be_in_viewport()
    dialog.get_by_role("button", name="Use the moshpit template text").click()
    expect(dialog.locator("pre.diff")).to_be_visible()
    page.set_viewport_size({"width": 844, "height": 390})  # a phone on its side: the text field and the error do not both fit
    f.write_text(committed + "half done\n")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(error).to_contain_text("not committed")
    expect(dialog.get_by_label("Role text")).to_be_focused()
    expect(error).to_be_in_viewport()


def test_a_change_made_meanwhile_is_shown_and_the_typed_text_stays(site, page):
    from playwright.sync_api import expect

    dialog = open_editor(page, site)
    field = dialog.get_by_label("Role text")
    field.fill("My text.")
    dialog.get_by_label("Why this change").fill("mine")
    dialog.get_by_role("button", name="Show the difference").click()
    expect(dialog.locator("pre.diff")).to_be_visible()  # the answer is here: the outside change comes after it
    f = site.repo / ROLE_FILE
    f.write_text(f.read_text() + "Somebody else's line.\n")
    run_git(site.repo, "commit", "-q", "-m", "outside", "--", ROLE_FILE)
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("Somebody else's line.")
    expect(field).to_have_value("My text.")
    dialog.get_by_role("button", name="Show the difference").click()  # against the new text, before a save is possible
    expect(dialog.locator("pre.diff .del").last).to_contain_text("-Somebody else's line.")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog.get_by_role("status")).to_contain_text("Saved")
    assert f.read_text().endswith("---\nMy text.\n")


def test_typed_text_is_not_lost_by_closing(site, page):
    from playwright.sync_api import expect

    dialog = open_editor(page, site, "Extra instructions")
    expect(dialog).to_contain_text("Only Garage Gus (A-05)")
    field = dialog.get_by_label("Extra instructions")
    field.fill("Use tabs.")
    page.keyboard.press("Escape")
    expect(dialog.get_by_role("alert")).to_contain_text("not saved")
    dialog.get_by_role("button", name="Keep editing").click()
    expect(field).to_have_value("Use tabs.")
    dialog.get_by_role("button", name="Back to the configuration").click()
    dialog.get_by_role("button", name="Discard my text").click()
    expect(dialog.get_by_text("Tools allowed")).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)


def test_a_text_the_agents_do_not_run_yet_can_be_loaded(site, page):
    from playwright.sync_api import expect

    f = site.repo / ROLE_FILE
    f.write_text(f.read_text() + "Outside line.\n")
    run_git(site.repo, "commit", "-q", "-m", "outside", "--", ROLE_FILE)
    dialog = open_editor(page, site)
    expect(dialog.get_by_role("alert")).to_contain_text("still run an older text")
    expect(dialog.get_by_label("Role text")).to_have_value(re.compile("Outside line.$"))
    assert fits(page, dialog)
    dialog.get_by_role("button", name="Save this text again").click()
    expect(dialog.get_by_role("status")).to_contain_text("Saved")
    expect(dialog.get_by_role("alert")).to_have_count(0)
    assert "Outside line." in site.next_prompt("A-05")


def test_a_text_that_cannot_be_edited_says_why(site, page):
    from playwright.sync_api import expect

    f = site.repo / ROLE_FILE
    f.write_text(f.read_text() + "half done\n")
    dialog = open_editor(page, site)
    expect(dialog.get_by_role("alert")).to_contain_text("not committed")
    expect(dialog.get_by_role("alert")).to_be_focused()  # there is no text field
    expect(dialog.get_by_label("Role text")).to_have_count(0)


def test_the_spec_review_screen_colours_every_changed_line(site, page):
    """The same component. A new spec has no header, and a changed line can itself start with dashes."""
    from playwright.sync_api import expect

    git = "diff --git a/s.md b/s.md\n--- a/s.md\n+++ b/s.md\n@@ -1,2 +1,2 @@\n kept\n--- old rule\n+++ new rule\n"
    items = [{"approval_id": f"AP-{n}", "title": f"Spec {n}", "item_id": None, "held_tasks": [], "diff": diff,
              "spec_path": "s.md", "created_at": "2026-01-01T00:00:00Z"}
             for n, diff in enumerate(["+# New\n+line\n", git])]
    page.route("**/v1/projects/demo/spec-review", lambda r: r.fulfill(json={"items": items}))
    page.goto(f"{site.url}/#/p/demo/spec-review")
    cards = page.locator(".spec-review")
    expect(cards.nth(0).locator("pre.diff .add")).to_have_text(["+# New\n", "+line\n"])
    expect(cards.nth(1).locator("pre.diff .add")).to_have_text(["+++ new rule\n"])
    expect(cards.nth(1).locator("pre.diff .del")).to_have_text(["--- old rule\n"])
