"""The page "What's built" before the signature, at phone and desktop width: a person corrects a line, answers a
question, asks for an area that was not read and signs.

No reader runs: the reading is written into the database, and a "Read this too" press is answered in the browser.

Skipped when playwright, a browser or ui/dist is missing."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from moshpit import built_store, db
from moshpit.flow import reading, reading_page
from tests.conftest import init_repo, run_git
from tests.test_ui_attached_page import sideways
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
VIEWPORTS = pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
AID = "invoice-desk"
QUESTION = "Is the monthly report still used?"
LINES = [
    ("What it is", "A web app where small companies write invoices and see who has paid."),
    ("What works today", "Write, copy and send an invoice."),
    ("What works today", "Import payments from a bank file."),
    ("Parts", "Web pages in React and a server in Python."),
    ("Run and test", "uv sync, then uv run pytest."),
    ("Weak spots", "The import of payments has no tests."),
    ("Weak spots", "Dates are saved in two formats."),
    ("Questions for you", QUESTION),
    ("app", "app.py starts the server."),
]


@pytest.fixture
def site(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("built")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "code")
    (repo / "legacy").mkdir()
    (repo / "legacy" / "old.py").write_text("print('old')\n")
    (repo / "app.py").write_text("print('toy')\n")
    run_git(repo, "add", "app.py", "legacy")
    run_git(repo, "commit", "-q", "-m", "app")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                     " VALUES (?,'Invoice desk',?,'looking','main',?,'2026-12-30T00:00:00+00:00')",
                     (AID, str(repo), commit))
        conn.commit()
        row = conn.execute("SELECT * FROM attach WHERE id = ?", (AID,)).fetchone()
        reading_page.make_project(conn, row, repo, None, "local")
        db.begin_write(conn)
        reading.new_reading(conn, AID, commit, 10, [("app", ["app.py"], "read"),
                                                    ("legacy", ["legacy/old.py"], "not_read")])
        conn.execute("UPDATE reading SET state = 'done'")
        conn.execute("UPDATE reading_area SET opened = 1 WHERE state = 'read'")
        for area, text in LINES:
            built_store.add_line(conn, AID, area, text, "reader", commit)
        conn.commit()
    finally:
        conn.close()
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        yield SimpleNamespace(base=base, path=path, repo=repo, commit=commit, app=app)


def _write(site, sql, *args):
    conn = db.connect(site.path)
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def opened(browser, site):  # noqa: F811
    contexts = []

    def go(viewport, address=f"/attach/{AID}/built"):
        touch = viewport["width"] < 500
        ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
        page = ctx.new_page()
        contexts.append((ctx, page))
        page.goto(f"{site.base}/#{address}")
        return page

    yield go
    for ctx, page in contexts:
        close_page(page)
        ctx.close()


def box(page, name):
    return page.get_by_role("region", name=name, exact=True)


def change_field(page, section):
    """Open the correction of a section and give the text box of its first line."""
    box(page, section).get_by_role("button", name="Correct").click()
    return box(page, section).get_by_role("textbox").first


@VIEWPORTS
def test_a_person_corrects_answers_and_signs(opened, site, viewport):
    from playwright.sync_api import expect

    page = opened(viewport)
    expect(page.get_by_role("heading", name="What’s built", exact=True)).to_be_visible()
    for section in ("What it is", "What works today", "Parts", "Run and test", "Weak spots", "Questions for you"):
        expect(box(page, section)).to_be_visible()
    expect(box(page, "Areas of the code").get_by_text("Opened 1 of 1 files")).to_be_visible()
    expect(box(page, "Not read").get_by_text("legacy")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("too$"))).to_have_count(0)  # reading is off
    sign = page.get_by_role("button", name="Sign it")
    expect(sign).to_be_enabled()
    assert sideways(page) <= 0

    field = change_field(page, "What it is")
    field.fill("An invoice app.")
    expect(sign).to_be_disabled()
    expect(page.get_by_text("Save or discard your change before you sign.")).to_be_visible()
    box(page, "What it is").get_by_role("button", name="Save").click()
    box(page, "What it is").get_by_role("button", name="Done").click()
    expect(box(page, "What it is").get_by_text("An invoice app.")).to_be_visible()
    expect(box(page, "What it is").get_by_text("your words")).to_be_visible()

    questions = box(page, "Questions for you")
    expect(questions.get_by_role("button", name="Answer", exact=True)).to_be_disabled()
    questions.get_by_role("button", name="No", exact=True).click()
    expect(questions.get_by_text("Your answer: No")).to_be_visible()
    questions.get_by_role("textbox", name=f"Your own answer to: {QUESTION}").fill("Only in December")
    expect(sign).to_be_disabled()
    questions.get_by_role("button", name="Answer", exact=True).click()
    expect(questions.get_by_text("Your answer: Only in December")).to_be_visible()
    expect(questions.get_by_text(QUESTION)).to_be_visible()
    assert sideways(page) <= 0

    sign.click()
    expect(page).to_have_url(f"{site.base}/#/p/{AID}")
    signed = (site.repo / ".moshpit" / "whats-built.md").read_text()
    assert "An invoice app. (a person)" in signed and "Answer: Only in December" in signed


def test_an_unsaved_text_can_be_discarded(opened):
    from playwright.sync_api import expect

    page = opened(DESKTOP)
    field = change_field(page, "Parts")
    field.fill("  ")
    expect(box(page, "Parts").get_by_role("button", name="Save")).to_be_disabled()
    field.fill("Something else")
    expect(box(page, "Parts").get_by_role("button", name="Done")).to_be_disabled()
    box(page, "Parts").get_by_role("button", name="Discard").click()
    expect(box(page, "Parts").get_by_role("textbox")).to_have_value("Web pages in React and a server in Python.")
    expect(page.get_by_role("button", name="Sign it")).to_be_enabled()


@VIEWPORTS
def test_read_this_too_names_the_area_that_was_not_read(opened, site, viewport):
    from playwright.sync_api import expect

    site.app.state.reading_on = True
    page = opened(viewport)
    page.route(re.compile(rf".*/v1/attach/{AID}/built/read$"),
               lambda route: route.fulfill(status=202, json={"areas": ["legacy"], "limit_usd": 10}))
    not_read = box(page, "Not read")
    expect(not_read.get_by_text("1 of 2 files")).to_be_visible()
    with page.expect_request(re.compile(r".*/built/read$")) as asked:
        not_read.get_by_role("button", name="Read legacy too").click()
    assert asked.value.post_data_json == {"areas": ["legacy"]}
    assert sideways(page) <= 0


def test_while_the_project_is_read_nothing_is_corrected_or_signed(opened, site):
    from playwright.sync_api import expect

    _write(site, "UPDATE reading SET state = 'running'")
    page = opened(DESKTOP)
    expect(page.get_by_role("button", name="Stop and use what is read")).to_be_visible()
    expect(page.get_by_role("button", name="Sign it")).to_be_disabled()
    expect(page.get_by_role("button", name="Correct")).to_have_count(0)
    expect(box(page, "Questions for you").get_by_role("textbox")).to_be_disabled()
    expect(box(page, "Questions for you").get_by_role("button", name="Yes")).to_be_disabled()
    _write(site, "UPDATE reading SET state = 'done'")  # the page looks again by itself
    expect(page.get_by_role("button", name="Sign it")).to_be_enabled()


def test_a_line_changed_elsewhere_keeps_the_typed_text_until_the_page_is_loaded_again(opened, site):
    from playwright.sync_api import expect

    page = opened(DESKTOP)
    field = change_field(page, "What it is")
    field.fill("An invoice app.")
    conn = db.connect(site.path)
    try:
        built_store.correct(conn, AID, "L-1", "Somebody else's words.")
        conn.commit()
    finally:
        conn.close()
    box(page, "What it is").get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("changed meanwhile")
    expect(field).to_have_value("An invoice app.")
    page.get_by_role("button", name="Load the page again").click()
    expect(box(page, "What it is").get_by_role("textbox")).to_have_value("Somebody else's words.")
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.get_by_role("button", name="Sign it")).to_be_enabled()


def test_a_page_that_changed_is_not_signed(opened, site):
    from playwright.sync_api import expect

    page = opened(DESKTOP)
    expect(page.get_by_role("button", name="Sign it")).to_be_enabled()
    conn = db.connect(site.path)
    try:
        built_store.add_line(conn, AID, "Weak spots", "A line the person has not seen.", "reader", site.commit)
        conn.commit()
    finally:
        conn.close()
    page.get_by_role("button", name="Sign it").click()
    expect(page.get_by_role("alert")).to_contain_text("the page changed")
    assert not (site.repo / ".moshpit").exists()
    page.get_by_role("button", name="Load the page again").click()
    expect(page.get_by_text("A line the person has not seen.")).to_be_visible()


def test_the_page_of_a_signed_project_leads_to_the_project(opened, site):
    from playwright.sync_api import expect

    _write(site, "UPDATE attach SET state = 'signed'")
    page = opened(DESKTOP)
    expect(page).to_have_url(f"{site.base}/#/p/{AID}")


def test_the_attached_page_leads_to_the_page_once_the_reading_is_over(opened, site):
    from playwright.sync_api import expect

    site.app.state.reading_on = True
    _write(site, "UPDATE attach SET state = 'reading'")
    page = opened(DESKTOP, f"/attach/{AID}")
    page.get_by_role("link", name="Check what was read and sign").click()
    expect(page).to_have_url(f"{site.base}/#/attach/{AID}/built")


def test_a_page_with_no_line_is_not_signed(opened, site):
    from playwright.sync_api import expect

    _write(site, "DELETE FROM built_line")
    page = opened(DESKTOP)
    expect(page.get_by_text("Nothing was read, so there is nothing to sign.")).to_be_visible()
    expect(page.get_by_role("button", name="Sign it")).to_be_disabled()
    expect(box(page, "What it is")).to_have_count(0)  # a section with no line is not shown


def test_a_reading_that_starts_while_a_line_is_open_closes_it(opened, site):
    from playwright.sync_api import expect

    page = opened(DESKTOP)
    change_field(page, "What it is")
    _write(site, "UPDATE reading SET state = 'running'")
    box(page, "Questions for you").get_by_role("button", name="Yes").click()  # the page looks again
    expect(box(page, "What it is").get_by_role("textbox")).to_have_count(0)


def test_a_folder_that_was_not_read_says_so_and_leads_back(opened, site):
    from playwright.sync_api import expect

    _write(site, "DELETE FROM reading_area")
    _write(site, "DELETE FROM reading")
    page = opened(DESKTOP)
    expect(page.get_by_role("alert")).to_contain_text("has not been read")
    page.get_by_role("link", name="Back to your project").click()
    expect(page).to_have_url(f"{site.base}/#/attach/{AID}")


def test_the_attached_page_has_no_way_to_sign_while_the_reading_runs(opened, site):
    from playwright.sync_api import expect

    site.app.state.reading_on = True
    _write(site, "UPDATE attach SET state = 'reading'")
    _write(site, "UPDATE reading SET state = 'running'")
    page = opened(DESKTOP, f"/attach/{AID}")
    expect(page.get_by_role("region", name="Reading by area")).to_be_visible()
    expect(page.get_by_role("link", name="Check what was read and sign")).to_have_count(0)


def test_a_first_start_that_failed_has_nothing_to_sign(opened, site):
    from playwright.sync_api import expect

    site.app.state.reading_on = True
    _write(site, "UPDATE attach SET state = 'reading'")
    _write(site, "DELETE FROM reading_area")
    _write(site, "DELETE FROM reading")
    page = opened(DESKTOP, f"/attach/{AID}")
    expect(page.get_by_role("region", name="Areas of your project")).to_be_visible()
    expect(page.get_by_role("link", name="Check what was read and sign")).to_have_count(0)
