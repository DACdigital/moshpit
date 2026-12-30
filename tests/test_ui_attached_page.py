"""The attached-folder page: the folder a person attached is looked at, not changed, until they say yes.

The page shows what moshpit found in the commit (the areas the files cut into, what is left out, the branch and the
version, whether it is the same as GitHub when that is known without a new call, the files not committed), holds the
note under "What do you want next?" and offers the one yes, "Start the project", which writes .moshpit/ and makes the
project. After the start, and for whoever opens the old address of a started project, the person lands on the
project's home page. Refusals (a note over the limit) show as text. Checked at phone and desktop width: no sideways
scroll, the note is kept, the refusal is readable.

Skipped when playwright, a browser or ui/dist is missing."""

import os
import re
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
SINGLE = "small-shop"
STARTED = "old-shop"
AREAS = ("src/billing", "src/pay", "src/web")


def _many_files(repo: Path, folder: str, count: int) -> None:
    """`count` source files in one folder: over the area limit the cut splits the top folder into its folders."""
    (repo / folder).mkdir(parents=True, exist_ok=True)
    for n in range(count):
        (repo / folder / f"part{n}.py").write_text(f"def part{n}(): pass\n")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("attach")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    # over the source limit in the top folder, so the cut splits it into the three folders: three areas. The
    # repository's own README is removed first: a top-level file would join an area and name it after the top folder.
    repo = init_repo(tmp / "code")
    run_git(repo, "rm", "-q", "README.md")
    for folder in AREAS:
        _many_files(repo, folder, 55)
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add code and a picture")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    # an upstream that is behind, so the page can say the folder is not the same as GitHub without fetching.
    origin = tmp / "origin.git"
    run_git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    run_git(repo, "remote", "add", "origin", str(origin))
    run_git(repo, "push", "-q", "-u", "origin", "main")
    (repo / "src" / "pay" / "part0.py").write_text("def part0(): pass  # newer\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "one commit ahead")
    (repo / "draft.txt").write_text("not committed\n")  # a file the working tree holds and the commit does not
    # a folder of its own with one area of top-level files only, and an upstream it is the same as.
    small = init_repo(tmp / "small")
    origin2 = tmp / "origin2.git"
    run_git(tmp, "init", "-q", "--bare", "-b", "main", str(origin2))
    run_git(small, "remote", "add", "origin", str(origin2))
    run_git(small, "push", "-q", "-u", "origin", "main")
    small_commit = run_git(small, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        for aid, name, folder, sha in ((LOOKING, "Invoice desk", repo, commit), (SINGLE, "Small shop", small, small_commit)):
            conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                         " VALUES (?,?,?,?,?,?,'2026-12-30T00:00:00+00:00')",
                         (aid, name, str(folder), "looking", "main", sha))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield base


@pytest.fixture
def started_server(tmp_path_factory):
    """A folder that has not started yet, so a test can press "Start the project" for real and land on the project.
    Function scope: starting a folder is a write, and the next test needs a folder that has not started."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("attach-started")
    path = tmp / "db" / "m.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init_db(path)
    repo = init_repo(tmp / "old")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    conn = db.connect(path)
    try:
        conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                     " VALUES (?,?,?,?,?,?,'2026-12-30T00:00:00+00:00')", (STARTED, "Old shop", str(repo), "looking",
                                                                          "main", commit))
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
def test_the_page_names_its_areas_what_was_found_and_what_is_left_out(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        areas = page.get_by_role("region", name="Areas of your project")
        areas.wait_for()
        text = areas.text_content() or ""
        assert all(folder in text for folder in AREAS), f"the areas are not named: {text!r}"
        assert "55 files" in text, "an area does not show its file count on the right"
        assert "top-level files" not in (page.locator("body").text_content() or ""), "the cut's internal name leaks to the page"
        left = page.get_by_role("region", name="Left out")
        assert "logo.png, a picture" in (left.text_content() or ""), "the picture is not named as left out in plain form"
        found = page.get_by_role("region", name="What moshpit found")
        found_text = found.text_content() or ""
        assert "main" in found_text, "the branch is not shown"
        assert "1 ahead" in found_text, f"the folder is one commit ahead but the page does not say so: {found_text!r}"
        assert "1 file you have not committed is left out" in found_text, found_text
        assert "in 3 areas" in found_text, found_text
        assert sideways(page) <= 0, f"the page scrolls sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_one_area_is_called_whole_project_and_github_status_shows_when_known(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, SINGLE)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        areas = page.get_by_role("region", name="Areas of your project")
        areas.wait_for()
        assert "Whole project" in (areas.text_content() or ""), "a single area of top-level files is not the whole project"
        assert "top-level files" not in (page.locator("body").text_content() or ""), "the cut's internal name leaks to the page"
        found = page.get_by_role("region", name="What moshpit found")
        assert "Same as GitHub" in (found.text_content() or ""), "the folder is the same as GitHub but the page does not say so"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_note_is_kept_and_a_refusal_shows_as_text(browser, server, viewport):
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        box = page.get_by_label("What do you want next?")
        box.wait_for()  # the card is there only once the look arrived
        assert "Write down what you want. It is kept in your notes." in (page.locator("body").text_content() or ""), "the note card text"
        assert box.get_attribute("maxlength") == "2000", "the note box has no length limit"
        box.fill("customers should pay by card")
        page.get_by_role("button", name="Save note").click()
        page.get_by_text("Note saved").wait_for()
        page.reload()
        page.get_by_label("What do you want next?").wait_for()
        assert page.get_by_label("What do you want next?").input_value() == "customers should pay by card", "the note is not kept"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_note_over_the_limit_is_refused_as_text(browser, server, viewport):
    """The box caps the length, so a refusal is proved by serving the server's 422 and reading it as text."""
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()

        def too_long(route):
            route.fulfill(status=422, content_type="application/json",
                          body='{"error": {"code": "NOTE_TOO_LONG", "message": "the note is over 2000 characters; write a shorter one"}}')

        page.route("**/attach/*/note", too_long)
        page.get_by_label("What do you want next?").fill("x")
        page.get_by_role("button", name="Save note").click()
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert "shorter" in (alert.text_content() or ""), "the refusal is not shown as text"
        assert sideways(page) <= 0, f"the refusal scrolls sideways at {viewport['width']} px"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_starting_lands_on_the_project_home_and_the_old_address_redirects(browser, started_server, viewport):
    ctx, page = open_attach(browser, started_server, viewport, STARTED)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        found = page.get_by_role("region", name="What moshpit found")
        assert "GitHub" not in (found.text_content() or ""), "the page promises a GitHub state it cannot know"
        page.get_by_role("button", name="Start the project").click()
        page.wait_for_url(re.compile(r"/p/" + STARTED))
        page.get_by_role("heading", name="Old shop").wait_for()
        assert page.get_by_role("button", name="Start the project").count() == 0, "the started project offers start again"
    finally:
        close_page(page)
        ctx.close()
    ctx, page = open_attach(browser, started_server, viewport, STARTED)  # the old address of a started project
    try:
        page.wait_for_url(re.compile(r"/p/" + STARTED))
        page.get_by_role("heading", name="Old shop").wait_for()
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
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_role("region", name="Areas of your project").wait_for()
        page.screenshot(path=str(out / f"1-read-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_home_after_start_screenshots(browser, started_server, viewport):
    if not SHOTS:
        pytest.skip("MOSHPIT_SHOTS is not set")
    out = Path(SHOTS)
    out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    ctx, page = open_attach(browser, started_server, viewport, STARTED)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_role("button", name="Start the project").click()
        page.wait_for_url(re.compile(r"/p/" + STARTED))
        page.get_by_role("heading", name="Old shop").wait_for()
        page.screenshot(path=str(out / f"1-home-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()