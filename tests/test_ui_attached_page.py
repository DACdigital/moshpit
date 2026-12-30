"""The attached-folder page (MOSH-323 1d): the folder a person attached is looked at, not changed, until they say yes.

The page shows every attach state: `looking` lists the areas the files cut into and what is left out, holds the "While
you wait" note and the "Skip reading" yes; `skipped` says the reading was skipped. Refusals (a note over the limit) show
as text. Checked at phone and desktop width: no sideways scroll, the note is kept, the refusal is readable.

Skipped when playwright, a browser or ui/dist is missing."""

import os
from pathlib import Path

import pytest

from moshpit import db
from tests.conftest import init_repo, run_git
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
LOOKING = "invoice-desk"
SKIPPED = "old-shop"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("attach")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "code")
    (repo / "src").mkdir()
    (repo / "src" / "billing.py").write_text("def invoice(): pass\n")
    (repo / "src" / "pay.py").write_text("def pay(): pass\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_pay.py").write_text("def test_pay(): pass\n")
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add code and a picture")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    # repo_path is unique, so the skipped folder is its own repo.
    other = init_repo(tmp / "old")
    other_commit = run_git(other, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        for aid, name, state, folder, sha in ((LOOKING, "Invoice desk", "looking", repo, commit),
                                              (SKIPPED, "Old shop", "skipped", other, other_commit)):
            conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                         " VALUES (?,?,?,?,?,?,'2026-12-30T00:00:00+00:00')",
                         (aid, name, str(folder), state, "main", sha))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield base


def open_attach(browser, base_url, viewport, aid):
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    page.goto(f"{base_url}/#/attach/{aid}")
    return ctx, page


def sideways(page) -> int:
    return page.evaluate("document.scrollingElement.scrollWidth - innerWidth")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_looked_folder_names_its_areas_and_what_is_left_out(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Reading your project").wait_for()
        areas = page.get_by_role("region", name="Reading by area")
        areas.wait_for()
        text = areas.text_content() or ""
        assert "billing" in text and "pay" in text, f"the areas are not named: {text!r}"
        left = page.get_by_role("region", name="Left out")
        assert "logo.png" in (left.text_content() or ""), "the picture is not named as left out"
        assert "picture" in (left.text_content() or ""), "the reason is not shown"
        assert sideways(page) <= 0, f"the page scrolls sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_note_is_kept_and_a_refusal_shows_as_text(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Reading your project").wait_for()
        box = page.get_by_label("While you wait")
        box.wait_for()
        assert box.get_attribute("maxlength") == "2000", "the note box has no length limit"
        box.fill("customers should pay by card")
        page.get_by_role("button", name="Save note").click()
        page.get_by_text("Note saved").wait_for()
        page.reload()
        page.get_by_label("While you wait").wait_for()
        assert page.get_by_label("While you wait").input_value() == "customers should pay by card", "the note is not kept"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_note_over_the_limit_is_refused_as_text(browser, server, viewport):
    """The box caps the length, so a refusal is proved by serving the server's 422 and reading it as text."""
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Reading your project").wait_for()

        def too_long(route):
            route.fulfill(status=422, content_type="application/json",
                          body='{"error": {"code": "NOTE_TOO_LONG", "message": "the note is over 2000 characters; write a shorter one"}}')

        page.route("**/attach/*/note", too_long)
        page.get_by_label("While you wait").fill("x")
        page.get_by_role("button", name="Save note").click()
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert "shorter" in (alert.text_content() or ""), "the refusal is not shown as text"
        assert sideways(page) <= 0, f"the refusal scrolls sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_skipped_folder_says_so_and_offers_nothing(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, SKIPPED)
    try:
        page.get_by_text("skipped the reading").wait_for()
        assert page.get_by_role("button", name="Skip reading").count() == 0, "a skipped folder offers skip again"
        assert page.get_by_role("region", name="Reading by area").count() == 0, "a skipped folder still reads areas"
        assert sideways(page) <= 0, f"the page scrolls sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


# ---- screenshots, only when MOSHPIT_SHOTS points at a folder (the evidence for the task) --------------------------
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_evidence_screenshots(browser, server, viewport):
    if not SHOTS:
        pytest.skip("MOSHPIT_SHOTS is not set")
    out = Path(SHOTS)
    out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    for aid, name in ((LOOKING, "read"), (SKIPPED, "skipped")):
        ctx, page = open_attach(browser, server, viewport, aid)
        try:
            page.get_by_role("heading", name="Reading your project").wait_for()
            if aid == LOOKING:
                page.get_by_role("region", name="Reading by area").wait_for()
            else:
                page.get_by_text("skipped the reading").wait_for()
            page.screenshot(path=str(out / f"1-{name}-{tag}.png"), full_page=True)
        finally:
            close_page(page)
            ctx.close()