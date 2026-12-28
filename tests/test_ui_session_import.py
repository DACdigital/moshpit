"""The pick screen for Claude Code sessions: list, pick, import, and how far the import is. The real app with fake
agents, a session store in a temporary folder, all content invented. Phone 390 px and desktop 1280 px.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import asyncio
import re
import threading
from pathlib import Path

import pytest

from tests.flow_env import make_api
from tests.test_session_import_run import write_session
from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
VIEWPORTS = [({"width": 390, "height": 844}, True), ({"width": 1280, "height": 900}, False)]
IDS = ["390px", "1280px"]
NARROW = [({"width": w, "height": 844}, True) for w in (481, 600)]  # between a phone and a tablet
ROUTE = "**/v1/projects/demo/discovery/sessions"


def sid(n: int) -> str:
    return f"{n:08d}-1111-4111-8111-111111111111"


def add_session(app, n: int, title: str) -> None:
    write_session(app.store, app.repo, sid(n), extra=[{"type": "custom-title", "customTitle": title}])


class App:
    """The served app. `release` lets the fake note writer report `note` (None: it ends without a report)."""

    def __init__(self, store: Path, repo: Path):
        self.store, self.repo, self.url = store, repo, ""
        self.release, self.note = threading.Event(), "## Done\n- a thing"


@pytest.fixture
def app(tmp_path, repo, monkeypatch):
    if not (Path(__file__).resolve().parents[1] / "ui" / "dist" / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    a = App(tmp_path / "cfg", repo)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(a.store))
    client, f = make_api(tmp_path, repo, monkeypatch)

    async def writer(sdk_client, text, tools):
        while not a.release.is_set():
            await asyncio.sleep(0.02)
        if a.note is not None:
            await tools.done(a.note, [])

    f.script.on["note-writer"] = writer
    a.script = f.script
    f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
    with serve(client.app) as base:
        a.url = base
        try:
            yield a
        finally:
            a.release.set()


@pytest.fixture
def screen(browser, app):  # noqa: F811
    """Open the Discovery screen; the test presses the button that opens the pick dialog."""
    opened = []

    def go(viewport, mobile):
        ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
        page = ctx.new_page()
        opened.append((ctx, page))
        page.goto(f"{app.url}/#/p/demo/discovery")
        return page

    yield go
    for ctx, page in opened:
        close_page(page)
        ctx.close()


def pick_dialog(page):
    page.get_by_role("button", name="Import sessions").click()
    return page.get_by_role("dialog", name="Import Claude Code sessions")


def box(dialog, title):
    return dialog.get_by_role("checkbox", name=re.compile(re.escape(title)))


def row(dialog, title):
    return dialog.locator("label.sess").filter(has_text=title)


@pytest.mark.parametrize("viewport,mobile", VIEWPORTS, ids=IDS)
def test_picked_sessions_are_imported_and_show_how_far_they_are(app, screen, viewport, mobile):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    add_session(app, 3, "Left out")
    page = screen(viewport, mobile)
    dialog = pick_dialog(page)
    button = dialog.get_by_role("button", name=re.compile("^Import"))
    box(dialog, "Cart rounding").wait_for()
    assert button.is_disabled()
    assert "work" in row(dialog, "Cart rounding").inner_text()  # the branch
    box(dialog, "Cart rounding").check()
    box(dialog, "Checkout page").check()
    assert button.text_content() == "Import 2 sessions"  # inner_text is in capitals by the style sheet
    button.click()
    dialog.get_by_text("writing the note").wait_for()
    dialog.get_by_text("waiting", exact=True).wait_for()
    assert box(dialog, "Left out").is_disabled() and button.is_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # the import goes on when the window is closed, and shows where it is when it is opened again
    dialog.get_by_role("button", name="Close").click()
    dialog = pick_dialog(page)
    dialog.get_by_text("writing the note").wait_for()
    app.release.set()
    row(dialog, "Cart rounding").get_by_text("note saved").wait_for()
    row(dialog, "Checkout page").get_by_text("note saved").wait_for()
    assert box(dialog, "Left out").is_enabled() and not box(dialog, "Cart rounding").is_checked()
    dialog.get_by_role("button", name="Close").click()
    page.locator(".srcs .src").filter(has_text="Checkout page").wait_for()


def test_a_note_that_fails_says_why(app, screen):
    add_session(app, 1, "Cart rounding")
    app.note = None
    app.release.set()
    dialog = pick_dialog(screen(*VIEWPORTS[0]))
    box(dialog, "Cart rounding").check()
    dialog.get_by_role("button", name="Import 1 session").click()
    row(dialog, "Cart rounding").get_by_text("failed: the analyst did not finish the note").wait_for()


@pytest.mark.parametrize("closed", [False, True], ids=["watched", "closed while it ran"])
def test_the_end_says_the_result_and_a_failed_session_stays_ticked(app, screen, closed):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    write_session(app.store, app.repo, sid(3), "NO-NOTE", extra=[{"type": "custom-title", "customTitle": "Search"}])

    async def writer(sdk_client, text, tools):
        while not app.release.is_set():
            await asyncio.sleep(0.02)
        if "NO-NOTE" not in text:
            await tools.done("## Done\n- a thing", [])

    app.script.on["note-writer"] = writer
    page = screen(*VIEWPORTS[0])
    dialog = pick_dialog(page)
    for title in ("Cart rounding", "Checkout page", "Search"):
        box(dialog, title).check()
    dialog.get_by_role("button", name="Import 3 sessions").click()
    dialog.get_by_text("The import is running").wait_for()
    if closed:
        dialog.get_by_role("button", name="Close").click()
    app.release.set()
    if closed:
        page.locator(".srcs .src").filter(has_text="Checkout page").wait_for()
        dialog = pick_dialog(page)
    dialog.get_by_text("2 notes saved, 1 failed").wait_for()
    assert box(dialog, "Search").is_checked()
    assert not box(dialog, "Cart rounding").is_checked() and not box(dialog, "Checkout page").is_checked()

    # a tick of the person's own takes the place of the result, and a saved session can be ticked again
    box(dialog, "Cart rounding").check()
    dialog.get_by_text("2 of at most 20 picked").wait_for()
    box(dialog, "Cart rounding").uncheck()
    dialog.get_by_text("2 notes saved, 1 failed").wait_for()

    app.release.clear()
    dialog.get_by_role("button", name="Import 1 session").click()  # only the failed one is sent again
    dialog.get_by_text("The import is running").wait_for()
    row(dialog, "Search").get_by_text("writing the note").wait_for()
    assert dialog.get_by_text("note saved").count() == 0 and dialog.get_by_text("waiting", exact=True).count() == 0
    app.release.set()
    dialog.get_by_text("1 failed", exact=True).wait_for()
    assert box(dialog, "Search").is_checked()


def test_a_refused_import_says_why_and_keeps_the_pick(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    page = screen(*VIEWPORTS[0])
    broken: list = []
    page.on("pageerror", broken.append)
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    box(dialog, "Checkout page").check()
    next(app.store.rglob(f"{sid(1)}.jsonl")).unlink()
    dialog.get_by_role("button", name="Import 2 sessions").click()
    dialog.get_by_role("alert").get_by_text("not in the list").wait_for()
    # the list is read again: the gone session leaves it, and the next press works
    box(dialog, "Cart rounding").wait_for(state="detached")
    assert box(dialog, "Checkout page").is_checked() and broken == []
    app.release.set()
    dialog.get_by_role("button", name="Import 1 session").click()
    row(dialog, "Checkout page").get_by_text("note saved").wait_for()


def test_a_refusal_names_the_session_by_its_title(app, screen):
    add_session(app, 1, "Cart rounding")
    page = screen(*VIEWPORTS[0])
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    path = next(app.store.rglob(f"{sid(1)}.jsonl"))
    path.write_text(path.read_text().replace(str(app.repo), "/somewhere/else"))
    dialog.get_by_role("button", name="Import 1 session").click()
    alert = dialog.get_by_role("alert")
    alert.get_by_text('session "Cart rounding" did not run in a folder of this project').wait_for()


def move_away(app, n: int) -> None:
    """Session `n` now says it ran outside the project, so the server refuses it by name."""
    path = next(app.store.rglob(f"{sid(n)}.jsonl"))
    path.write_text(path.read_text().replace(str(app.repo), "/somewhere/else"))


def test_a_refusal_keeps_the_signs_of_a_title_that_look_like_a_pattern(app, screen):
    add_session(app, 1, "Price $& and $$ rounding")
    dialog = pick_dialog(screen(*VIEWPORTS[0]))
    box(dialog, "rounding").check()
    move_away(app, 1)
    dialog.get_by_role("button", name="Import 1 session").click()
    dialog.get_by_role("alert").get_by_text('session "Price $& and $$ rounding" did not run').wait_for()


def test_a_refusal_marks_the_row_among_sessions_of_one_title(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Cart rounding")
    dialog = pick_dialog(screen(*VIEWPORTS[0]))
    rows = dialog.locator("label.sess")
    rows.nth(1).wait_for()
    for n in range(2):
        rows.nth(n).get_by_role("checkbox").check()
    move_away(app, 2)
    dialog.get_by_role("button", name="Import 2 sessions").click()
    marked = rows.filter(has_text="refused, see the message below")
    marked.wait_for()
    assert marked.count() == 1
    marked.get_by_role("checkbox").uncheck()
    app.release.set()
    dialog.get_by_role("button", name="Import 1 session").click()
    dialog.get_by_text("1 note saved", exact=True).wait_for()
    assert rows.filter(has_text="refused").count() == 0


def ended(n: int, state: str) -> dict:
    return {"id": sid(n), "state": state, "reason": "it failed" if state == "failed" else None, "source": None}


def ticked_before_the_progress_is_known(app, screen, sessions: int, ticks: int, progress: list[dict]):
    """A dialog where the person ticked `ticks` sessions and the end of an import arrived after that."""
    for n in range(1, sessions + 1):
        add_session(app, n, f"Session number {n:02d}")
    page = screen(*VIEWPORTS[1])
    held = hold(page, "GET")
    page.reload()
    dialog = pick_dialog(page)
    for n in range(1, ticks + 1):
        box(dialog, f"Session number {n:02d}").check()
    until(lambda: len(held) >= 2, "the card and the dialog ask for the progress", pump=pump(page))
    while held:
        held.pop().fulfill(json={"items": progress})
    return dialog


def test_the_failed_of_an_import_do_not_take_the_ticks_past_twenty(app, screen):
    dialog = ticked_before_the_progress_is_known(app, screen, 23, 20, [ended(n, "failed") for n in (21, 22, 23)])
    row(dialog, "Session number 21").get_by_text("failed: it failed").wait_for()
    dialog.get_by_role("button", name="Import 20 sessions").wait_for()
    assert not box(dialog, "Session number 21").is_checked()


def test_the_end_of_an_import_keeps_the_ticks_of_other_sessions(app, screen):
    dialog = ticked_before_the_progress_is_known(app, screen, 3, 1, [ended(2, "done"), ended(3, "failed")])
    dialog.get_by_role("button", name="Import 2 sessions").wait_for()
    assert box(dialog, "Session number 01").is_checked() and box(dialog, "Session number 03").is_checked()


def test_an_import_refused_because_one_runs_shows_that_one(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    first, second = screen(*VIEWPORTS[1]), screen(*VIEWPORTS[1])
    stale = pick_dialog(second)
    box(stale, "Checkout page").check()
    dialog = pick_dialog(first)
    box(dialog, "Cart rounding").check()
    dialog.get_by_role("button", name="Import 1 session").click()
    dialog.get_by_text("writing the note").wait_for()
    stale.get_by_role("button", name="Import 1 session").click()
    stale.get_by_role("alert").get_by_text("still running").wait_for()
    row(stale, "Cart rounding").get_by_text("writing the note").wait_for()


def test_a_session_with_a_note_says_so_after_later_imports(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    app.release.set()
    page = screen(*VIEWPORTS[1])
    dialog = pick_dialog(page)
    for title in ("Cart rounding", "Checkout page"):
        box(dialog, title).check()
        dialog.get_by_role("button", name="Import 1 session").click()
        row(dialog, title).get_by_text("note saved").wait_for()
    row(dialog, "Cart rounding").get_by_text("has a note").wait_for()
    page.reload()  # nothing kept by the page: the sources say which have a note
    dialog = pick_dialog(page)
    row(dialog, "Cart rounding").get_by_text("has a note").wait_for()


def test_a_running_import_is_counted_in_the_dialog_and_on_the_card(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    page = screen(*VIEWPORTS[0])
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    box(dialog, "Checkout page").check()
    dialog.get_by_role("button", name="Import 2 sessions").click()
    dialog.get_by_text("The import is running: 0 of 2 notes saved").wait_for()
    dialog.get_by_role("button", name="Close").click()
    card = page.get_by_text("Importing sessions: 0 of 2 notes saved")
    card.wait_for()
    app.release.set()
    card.wait_for(state="detached")


@pytest.mark.parametrize("viewport,mobile", VIEWPORTS + NARROW, ids=IDS + ["481px", "600px"])
def test_a_note_in_the_sources_shows_its_title(app, screen, viewport, mobile):
    add_session(app, 1, "Cart rounding")
    app.release.set()
    page = screen(viewport, mobile)
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    dialog.get_by_role("button", name="Import 1 session").click()
    row(dialog, "Cart rounding").get_by_text("note saved").wait_for()
    dialog.get_by_role("button", name="Close").click()
    title = page.locator(".srcs .src .t").filter(has_text="Cart rounding")
    title.wait_for()
    assert title.bounding_box()["width"] >= 80
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("viewport,mobile", VIEWPORTS, ids=IDS)
def test_at_most_twenty_can_be_picked(app, screen, viewport, mobile):
    for n in range(1, 22):
        add_session(app, n, f"Session number {n:02d}")
    page = screen(viewport, mobile)
    dialog = pick_dialog(page)
    boxes = dialog.get_by_role("checkbox")
    boxes.nth(20).wait_for()
    # a long list scrolls in its own box: the buttons under it stay on the screen
    button = dialog.get_by_role("button", name=re.compile("^Import"))
    assert button.evaluate("e => e.getBoundingClientRect().bottom <= window.innerHeight")
    for n in range(20):
        boxes.nth(n).check()
    assert boxes.nth(20).is_disabled() and boxes.nth(0).is_enabled()
    dialog.get_by_text("20 of at most 20 picked").wait_for()
    boxes.nth(0).uncheck()
    assert boxes.nth(20).is_enabled()


@pytest.mark.parametrize("viewport,mobile", VIEWPORTS, ids=IDS)
def test_no_sessions_is_said(app, screen, viewport, mobile):
    dialog = pick_dialog(screen(viewport, mobile))
    dialog.get_by_text("No Claude Code sessions of this project").wait_for()
    assert dialog.get_by_role("checkbox").count() == 0


def test_closing_keeps_the_ticks_of_the_sessions_still_there(app, screen):
    add_session(app, 1, "Cart rounding")
    add_session(app, 2, "Checkout page")
    page = screen(*VIEWPORTS[0])
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    box(dialog, "Checkout page").check()
    for control in (row(dialog, "Cart rounding"), dialog.get_by_role("button", name="Close"),
                    dialog.get_by_role("button", name="Import 2 sessions")):
        assert control.bounding_box()["height"] >= 44  # a finger's size
    dialog.get_by_role("button", name="Close").click()
    next(app.store.rglob(f"{sid(2)}.jsonl")).unlink()
    dialog = pick_dialog(page)
    dialog.get_by_role("button", name="Import 1 session").wait_for()
    assert box(dialog, "Cart rounding").is_checked()


def hold(page, method):
    """Hold the requests of `method` to the import route, so the test says when and how each is answered."""
    held: list = []
    page.route(f"{ROUTE}/import", lambda r: held.append(r) if r.request.method == method else r.continue_())
    return held


def test_nothing_starts_before_the_server_says_no_import_is_running(app, screen):
    add_session(app, 1, "Cart rounding")
    page = screen(*VIEWPORTS[1])
    held = hold(page, "GET")
    page.reload()  # the card asks for the progress as soon as it is shown
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    button = dialog.get_by_role("button", name="Import 1 session")
    until(lambda: len(held) >= 2, "the card and the dialog ask for the progress", pump=pump(page))
    assert button.is_disabled()
    while held:
        held.pop().fulfill(json={"items": [{"id": sid(2), "state": "running", "reason": None, "source": None}]})
    dialog.get_by_text("The import is running").wait_for()
    assert button.is_disabled() and box(dialog, "Cart rounding").is_disabled()


def test_a_second_press_does_not_start_a_second_import(app, screen):
    add_session(app, 1, "Cart rounding")
    page = screen(*VIEWPORTS[1])
    held = hold(page, "POST")
    dialog = pick_dialog(page)
    box(dialog, "Cart rounding").check()
    button = dialog.get_by_role("button", name="Import 1 session")
    button.click()
    until(lambda: held, "the import is sent", pump=pump(page))
    assert button.is_disabled()
    held.pop().fulfill(status=409, json={"detail": "finish or stop the analyst first"})
    dialog.get_by_role("alert").get_by_text("finish or stop the analyst first").wait_for()
    assert button.is_enabled()


def test_a_progress_that_does_not_load_says_why(app, screen):
    add_session(app, 1, "Cart rounding")
    page = screen(*VIEWPORTS[1])
    page.route(f"{ROUTE}/import", lambda r: r.fulfill(status=500, json={"detail": "no progress now"}))
    dialog = pick_dialog(page)
    dialog.get_by_role("alert").get_by_text("no progress now").wait_for()
    box(dialog, "Cart rounding").check()
    page.unroute(f"{ROUTE}/import")
    dialog.get_by_role("button", name="Try again").click()
    dialog.get_by_role("alert").wait_for(state="detached")
    assert dialog.get_by_role("button", name="Import 1 session").is_enabled()


def test_a_list_that_does_not_load_can_be_tried_again(app, screen):
    add_session(app, 1, "Cart rounding")
    page = screen(*VIEWPORTS[1])
    page.route(ROUTE, lambda r: r.fulfill(status=500, body='{"detail": "the store is not readable"}'))
    dialog = pick_dialog(page)
    dialog.get_by_role("alert").get_by_text("the store is not readable").wait_for()
    page.unroute(ROUTE)
    dialog.get_by_role("button", name="Try again").click()
    box(dialog, "Cart rounding").wait_for()
