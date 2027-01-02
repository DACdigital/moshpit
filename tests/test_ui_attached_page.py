"""The attached-folder page: the folder a person attached is looked at, not changed, until they say yes.

The page shows what moshpit found in the commit (the areas the files cut into, folded with their counts, what is left
out, the branch and the version, the GitHub lines only where the upstream is known to be on GitHub and the first
fetch worked, the files not committed), holds the note under "What do you want next?" and offers the one yes,
"Start the project", which writes .moshpit/, keeps the note on the project and makes the project. After the start,
and for whoever opens the old address of a started project, the person lands on the project's home page. Refusals (a
note over the limit) show as text. Checked at phone and desktop width: no sideways scroll, the note is kept and can
be cleared, the refusal is readable, the file lists fold and open on a click, the phone order puts the found, the
note and Start before them, and the start keeps an unsaved note on the project's Notes page.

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
    # pictures only, so the cut leaves them out: seven of them, more than five, so the left-out list folds.
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8))
    for n in range(6):
        (repo / f"pic{n}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add code and pictures")
    commit = run_git(repo, "rev-parse", "HEAD").strip()
    # an upstream that is behind, so the page can say the folder is not the same as GitHub without fetching. The
    # push goes to a local bare repository; the URL then says GitHub, so the page knows the upstream is on GitHub.
    origin = tmp / "origin.git"
    run_git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    run_git(repo, "remote", "add", "origin", str(origin))
    run_git(repo, "push", "-q", "-u", "origin", "main")
    run_git(repo, "remote", "set-url", "origin", "https://github.com/acme/origin.git")
    (repo / "src" / "pay" / "part0.py").write_text("def part0(): pass  # newer\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "one commit ahead")
    (repo / "draft.txt").write_text("not committed\n")  # a file the working tree holds and the commit does not
    # a folder of its own with one area from a top-level file only, and an upstream it is the same as.
    small = init_repo(tmp / "small")
    (small / "shop.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8))
    run_git(small, "add", ".")
    run_git(small, "commit", "-q", "-m", "add a picture")
    origin2 = tmp / "origin2.git"
    run_git(tmp, "init", "-q", "--bare", "-b", "main", str(origin2))
    run_git(small, "remote", "add", "origin", str(origin2))
    run_git(small, "push", "-q", "-u", "origin", "main")
    run_git(small, "remote", "set-url", "origin", "https://github.com/acme/shop.git")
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
    app = create_app(path, ui_dist=DIST)
    app.state.reading_on = False  # the page without the reading; with it: test_ui_attached_reading, test_ui_reading_on
    with serve(app) as base:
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
    app = create_app(path, ui_dist=DIST)
    app.state.reading_on = False  # the page without the reading
    with serve(app) as base:
        yield base


def _serve(route, mutate) -> None:
    """Answer the page's own GET with a changed copy of the real answer: the page is shown states the fixtures
    cannot hold (a GitHub upstream that failed its fetch, a capped listing) without faking the server."""
    response = route.fetch()
    body = response.json()
    mutate(body)
    route.fulfill(response=response, json=body)


def open_attach(browser, base_url, viewport, aid, mutate=None):
    """Open the attached-folder page. `mutate` changes the folder's own answer on its way to the page.

    The route goes in before the load, never after it: a request that is already on its way is not intercepted, and
    the page looks at its folder exactly once (`ui/src/screens/Attached.tsx:23`, no `live`), so a route installed
    after `goto` can miss that one look and leave the real answer on the page for the whole test."""
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    if mutate is not None:
        page.route(f"**/attach/{aid}", lambda route: _serve(route, mutate))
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
        assert "1 commit is not on GitHub yet" in found_text, f"the folder is one commit ahead but the page does not say so: {found_text!r}"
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
        assert "Whole project" in (areas.text_content() or ""), "a single area is the whole project, whatever its name"
        assert "top-level files" not in (page.locator("body").text_content() or ""), "the cut's internal name leaks to the page"
        found = page.get_by_role("region", name="What moshpit found")
        assert "Same as GitHub" in (found.text_content() or ""), "the folder is the same as GitHub but the page does not say so"
        assert "files in the whole project" in (found.text_content() or ""), "the found line does not call the one area the whole project"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport, note", [
    # the module's project is shared: a saved note leaves the page, and Save is off for text already saved, so each
    # run that saves a note saves its own
    (PHONE, "customers should pay by card"),
    (DESKTOP, "customers should pay by bank transfer"),
], ids=["phone", "desktop"])
def test_the_note_is_kept_and_a_refusal_shows_as_text(browser, server, viewport, note):
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        box = page.get_by_label("What do you want next?")
        box.wait_for()  # the card is there only once the look arrived
        assert "Write down what you want. It is kept in your notes." in (page.locator("body").text_content() or ""), "the note card text"
        assert box.get_attribute("maxlength") == "2000", "the note box has no length limit"
        box.fill(note)
        page.get_by_role("button", name="Save note").click()
        page.get_by_text("Note saved").wait_for()
        page.reload()
        page.get_by_label("What do you want next?").wait_for()
        assert page.get_by_label("What do you want next?").input_value() == note, "the note is not kept"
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


def test_a_start_whose_save_is_refused_shows_the_text_and_starts_nothing(browser, server):
    """Start saves an unsaved note first: when that save is refused, the refusal shows as text and the folder is not
    started — no project is made, the page stays where it is."""
    ctx, page = open_attach(browser, server, DESKTOP, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()

        def too_long(route):
            route.fulfill(status=422, content_type="application/json",
                          body='{"error": {"code": "NOTE_TOO_LONG", "message": "the note is over 2000 characters; write a shorter one"}}')

        page.route("**/attach/*/note", too_long)
        page.get_by_label("What do you want next?").fill("a note no other test saves, refused at Start")
        page.get_by_role("button", name="Start the project").click()
        alert = page.get_by_role("alert")
        alert.wait_for()
        assert "shorter" in (alert.text_content() or ""), "the refused save during Start does not show as text"
        assert "/attach/" in page.url, f"Start went on and left the folder: {page.url}"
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


def test_the_pages_one_look_is_answered_by_the_test_route(browser, server):
    """The page looks at its folder exactly once (`ui/src/screens/Attached.tsx:23`, no `live`), and that look goes
    out about 45 ms after the load event `page.goto` waits for. A route installed after `goto` therefore has a
    narrow window in which to catch it: miss it and the real answer stays on the page for the whole test, which is
    how the tests below failed at random. `open_attach` puts the route in before the load, so the look is the
    test's to answer."""
    answered = []

    def mutate(body):
        answered.append(body["areas"][0]["name"])
        body["areas"][0]["name"] = "the test answered this look"

    ctx, page = open_attach(browser, server, DESKTOP, LOOKING, mutate=mutate)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_label("What do you want next?").wait_for()  # the card is there only once the look arrived
        text = page.locator("body").text_content() or ""
        assert "the test answered this look" in text, f"the page shows the real answer, not the test's: {text!r}"
        assert len(answered) == 1, f"the folder was looked at {len(answered)} times, not once"
    finally:
        close_page(page)
        ctx.close()


GITHUB_LINES = [
    ({"ahead": 1, "behind": 0, "github": True}, None, ["1 commit is not on GitHub yet"]),
    ({"ahead": 2, "behind": 0, "github": True}, None, ["2 commits are not on GitHub yet"]),
    ({"ahead": 0, "behind": 1, "github": True}, None, ["GitHub has 1 commit you do not have here"]),
    ({"ahead": 0, "behind": 2, "github": True}, None, ["GitHub has 2 commits you do not have here"]),
    ({"ahead": 2, "behind": 3, "github": True}, None,
     ["2 commits are not on GitHub yet", "GitHub has 3 commits you do not have here"]),
    ({"ahead": 0, "behind": 0, "github": True}, None, ["Same as GitHub"]),
    ({"ahead": 1, "behind": 0, "github": False}, None, []),
    ({"ahead": 1, "behind": 0, "github": True}, {"fetch_problem": "the fetch failed"}, []),
    ({"upstream": None, "ahead": None, "behind": None, "github": False}, None, []),
]


@pytest.mark.parametrize("folder, first_look, lines", GITHUB_LINES)
def test_the_github_lines_say_only_what_is_known(browser, server, folder, first_look, lines):
    """The GitHub lines show only where they are known: the upstream's remote is on GitHub and the first fetch
    worked. Ahead and behind take the product owner's words, both lines when both are true, nothing when unknown."""
    def mutate(body):
        body["folder"].update(folder)
        if first_look:
            body["first_look"].update(first_look)

    ctx, page = open_attach(browser, server, DESKTOP, LOOKING, mutate=mutate)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        found_text = page.get_by_role("region", name="What moshpit found").text_content() or ""
        for line in lines:
            assert line in found_text, f"{line!r} is missing: {found_text!r}"
        if not lines:
            assert "GitHub" not in found_text, f"a GitHub line shows when it is not known: {found_text!r}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("state, line", [
    ("reading", "moshpit is working on this folder elsewhere; this page only looks."),
    ("to_sign", "This folder is signed in."),
    ("signed", "This folder is signed in."),
])
def test_the_state_lines_say_what_happened_without_promising_reading(browser, server, state, line):
    """The lines of the other states spoke of reading, which this page does not do: they say what happened."""
    ctx, page = open_attach(browser, server, DESKTOP, LOOKING,
                            mutate=lambda body: body.update(state=state))
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        assert (page.locator("p.note").first.text_content() or "").strip() == line
    finally:
        close_page(page)
        ctx.close()


def test_no_source_files_says_so_without_promising_reading(browser, server):
    """An area-less folder said "No source files to read": the page does not read, it found none."""
    def mutate(body):
        body.update(areas=[], left_out=[], left_out_total=0)

    ctx, page = open_attach(browser, server, DESKTOP, LOOKING, mutate=mutate)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_label("What do you want next?").wait_for()  # the card is there only once the look arrived
        text = page.locator("body").text_content() or ""
        assert "No source files found." in text, text
        assert "to read" not in text, f"the page still speaks of reading: {text!r}"
    finally:
        close_page(page)
        ctx.close()


def test_the_file_lists_are_closed_at_first_and_open_on_a_click(browser, server):
    """Every path was listed, which buries the note and Start on a phone: the areas and the left-out list fold,
    the counts stay in the summary, and a click opens the list."""
    ctx, page = open_attach(browser, server, DESKTOP, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        areas = page.get_by_role("region", name="Areas of your project")
        areas.wait_for()
        first = areas.locator("details").first
        assert first.locator("summary").count() == 1, "the areas are not folded: no summary to open them"
        assert not first.locator(".attach-files").is_visible(), "an area lists its files before it is opened"
        assert "55 files" in (first.locator("summary").text_content() or ""), "the area's count is not in its summary"
        first.locator("summary").click()
        assert first.locator(".attach-files").is_visible(), "clicking the area does not open its files"
        left = page.get_by_role("region", name="Left out")
        fold = left.locator("details")
        assert fold.count() == 1, "the left-out list is not folded"
        assert not left.locator(".attach-left").is_visible(), "left out lists paths before it is opened"
        assert "7 paths are left out" in (fold.locator("summary").text_content() or ""), "the left-out count is not in its summary"
        fold.locator("summary").click()
        assert left.locator(".attach-left").is_visible(), "clicking left out does not open the list"
        assert "logo.png, a picture" in (left.text_content() or ""), "the picture is not named as left out"
    finally:
        close_page(page)
        ctx.close()


def test_left_out_of_five_or_fewer_is_a_plain_list(browser, server):
    """Five entries or fewer need no folding: the paths show as they are."""
    ctx, page = open_attach(browser, server, DESKTOP, SINGLE)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        left = page.get_by_role("region", name="Left out")
        left.wait_for()
        assert left.locator("details").count() == 0, "a short left-out list is folded"
        assert left.locator(".attach-left li").first.is_visible(), "the left-out paths do not show"
        assert "shop.png, a picture" in (left.text_content() or ""), left.text_content()
    finally:
        close_page(page)
        ctx.close()


def test_the_page_says_how_many_more_there_are_when_a_listing_is_capped(browser, server):
    """The server caps the listed paths and keeps the counts true: a capped area and a capped left-out list each
    say how many more there are."""
    def mutate(body):
        body["areas"][0]["files"] = body["areas"][0]["files"][:40]  # 55 files, 40 listed
        body["left_out_total"] = 300  # 7 listed of 300

    ctx, page = open_attach(browser, server, DESKTOP, LOOKING, mutate=mutate)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        areas = page.get_by_role("region", name="Areas of your project")
        areas.wait_for()
        first = areas.locator("details").first
        assert "55 files" in (first.locator("summary").text_content() or ""), "the capped area does not keep its true count"
        first.locator("summary").click()
        assert "and 15 more" in (first.text_content() or ""), "a capped area does not say how many more files there are"
        left = page.get_by_role("region", name="Left out")
        fold = left.locator("details")
        assert "300 paths are left out" in (fold.locator("summary").text_content() or ""), "the left-out total is not shown"
        fold.locator("summary").click()
        assert "and 293 more" in (left.text_content() or ""), "a capped left-out list does not say how many more there are"
    finally:
        close_page(page)
        ctx.close()


def test_on_a_phone_the_found_note_and_start_come_before_the_file_lists(browser, server):
    """On a phone the file lists would bury the note and Start: found, note and Start come first, areas and left
    out after. The computer keeps its two columns."""
    ctx, page = open_attach(browser, server, PHONE, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_role("region", name="Areas of your project").wait_for()
        for c in ("attach-found", "attach-note", "attach-start", "attach-areas-panel", "attach-left-panel"):
            assert page.locator("." + c).count() == 1, f"the section {c} is missing"
        tops = page.evaluate("""() => Object.fromEntries(['attach-found', 'attach-note', 'attach-start',
            'attach-areas-panel', 'attach-left-panel']
            .map((c) => [c, document.querySelector('.' + c).getBoundingClientRect().top + scrollY]))""")
        assert (tops["attach-found"] < tops["attach-note"] < tops["attach-start"]
                < tops["attach-areas-panel"] < tops["attach-left-panel"]), tops
    finally:
        close_page(page)
        ctx.close()


def test_starting_saves_an_unsaved_note_and_it_shows_on_the_projects_notes(browser, started_server):
    """The page said the note is kept in the notes, but nothing showed it and Start dropped an unsaved one: Start
    saves what was typed first, and the start puts the note on the project's Notes page, labelled "Start"."""
    ctx, page = open_attach(browser, started_server, DESKTOP, STARTED)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_label("What do you want next?").fill("customers should pay by card")
        page.get_by_role("button", name="Start the project").click()  # no Save note pressed
        page.wait_for_url(re.compile(r"/p/" + STARTED))
        page.goto(f"{started_server}/#/p/{STARTED}/notes")
        page.get_by_role("heading", name="Notes", exact=True).wait_for()  # not the "Open notes" section
        page.get_by_text("customers should pay by card").wait_for(timeout=10_000)
        assert "Start page" in (page.locator("body").text_content() or ""), "the note does not say where it was written"
    finally:
        close_page(page)
        ctx.close()


def test_a_saved_note_can_be_cleared(browser, server):
    """Save was off when the box was empty, so a saved note could not be cleared: Save is off only when nothing
    changed, and an empty box saves an empty note."""
    from playwright.sync_api import expect
    ctx, page = open_attach(browser, server, DESKTOP, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        box = page.get_by_label("What do you want next?")
        box.wait_for()
        save = page.get_by_role("button", name="Save note")
        box.fill("the shop opens at nine")  # a text no other test leaves saved on this shared project
        # the save reloads the view; wait for that GET so the page knows the saved note before the box is cleared
        with page.expect_response(lambda r: r.url.endswith(f"/attach/{LOOKING}") and r.request.method == "GET"):
            save.click()
        page.get_by_text("Note saved").wait_for()
        expect(save).to_be_disabled()  # the reloaded view knows the saved note, so nothing has changed
        box.fill("")
        expect(save).to_be_enabled()  # a cleared box can be saved, so a saved note can be cleared
        save.click()
        page.get_by_text("Note saved").wait_for()
        page.reload()
        page.get_by_label("What do you want next?").wait_for()
        assert page.get_by_label("What do you want next?").input_value() == "", "the cleared note came back"
        expect(save).to_be_disabled()  # Save is on only when something changed
    finally:
        close_page(page)
        ctx.close()


# ---- screenshots: the tests always run; PNGs are written only when MOSHPIT_SHOTS points at a folder ----------------
SHOTS = os.environ.get("MOSHPIT_SHOTS")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_evidence_screenshots(browser, server, viewport):
    out = Path(SHOTS) if SHOTS else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    ctx, page = open_attach(browser, server, viewport, LOOKING)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        areas = page.get_by_role("region", name="Areas of your project")
        areas.wait_for()
        if out:
            page.screenshot(path=str(out / f"1-read-{tag}.png"), full_page=True)
        areas.locator("details summary").first.click()  # one area open, the rest folded
        if out:
            page.screenshot(path=str(out / f"2-area-open-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_home_after_start_screenshots(browser, started_server, viewport):
    out = Path(SHOTS) if SHOTS else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    ctx, page = open_attach(browser, started_server, viewport, STARTED)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        page.get_by_role("button", name="Start the project").click()
        page.wait_for_url(re.compile(r"/p/" + STARTED))
        page.get_by_role("heading", name="Old shop").wait_for()
        if out:
            page.screenshot(path=str(out / f"1-home-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()