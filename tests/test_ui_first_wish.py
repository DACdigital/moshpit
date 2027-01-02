"""The wish from the start page reaches the first planning: after "Start the project" on the attached folder's page,
the note is the project's first wish. The "Your move" card shows it, and "Start planning" takes it with it: the
planner's first message holds it and the note is marked taken. No wish means the start is as before; an edited wish
goes as the new text; a start made twice sends it once; a start that fails takes nothing and keeps it on the card; a
later "Plan more work" does not resend it; a long or an odd wish arrives as written; a note written on another page
and a replan card on a planned project carry nothing; the button waits for the notes and stops when they cannot be
read; the lead's build-start notice lands before the planner's prompt and does not mask the wish; the card before
planning heads with the wish, shows one gold button with the wish above it, and carries the plain words for the
missing test command; the started card keeps its heading and the plain words, and outlines its Sync button. A real
server and browser, fake SDK, at phone and desktop width. Skipped when playwright, a browser or ui/dist is missing."""

import asyncio
import os
import re
import socket
import threading
from pathlib import Path

import pytest

from moshpit.workers.base import AuthStatus
from tests.conftest import init_repo, run_git
from tests.fakes import init_msg
from tests.run_env import Env, OkAdapter
from tests.test_ui_attached_page import open_attach, sideways
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.test_ui_resume import DIST
from tests.test_ui_start_planning import ASKED, next_with
from tests.ui_routes import Held, close_page, pump
from tests.waiting import until

DESKTOP = {"width": 1280, "height": 900}
WISH = "old-shop"
WISH_TEXT = "customers should pay by card"
SHOTS = os.environ.get("MOSHPIT_SHOTS")
GOLD = "rgb(232, 184, 74)"  # --gold in ui/src/base.css, as the computed background of a .btn-go button shows it
NEW_WORDS = "moshpit does not know your test command yet. Accept or type it under Commands to review"


@pytest.fixture
def wish_server(tmp_path, repo, monkeypatch):
    """The server's address, its environment and its app, with one attached folder that has not started: a test
    presses "Start the project" for real, so the wish goes through the start page's own path. The planner is a fake
    SDK; the seat check passes unless the test swaps the adapter."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    e = Env(tmp_path, repo, monkeypatch)
    old = init_repo(tmp_path / "old")
    commit = run_git(old, "rev-parse", "HEAD").strip()
    e.conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                   " VALUES (?,?,?,?,?,?,'2026-12-30T00:00:00+00:00')",
                   (WISH, "Old shop", str(old), "looking", "main", commit))
    e.conn.commit()
    app = create_app(e.db_path, ui_dist=DIST)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, True  # no real Claude behind the app
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    until(lambda: srv.started, "the test server started", observe=lambda: f"started={srv.started}")
    yield f"http://127.0.0.1:{port}", e, app
    srv.should_exit = True
    t.join(timeout=5)
    e.close()


def start_project(browser, base, viewport, wish=WISH_TEXT):
    """The person opens the attached folder, writes the wish (when there is one) and presses "Start the project":
    the start lands on "Where next?", and the helper goes on to the home page, where the "Your move" card waits."""
    ctx, page = open_attach(browser, base, viewport, WISH)
    page.get_by_role("heading", name="Your project").wait_for()
    if wish is not None:
        page.get_by_label("What do you want next?").fill(wish)
    page.get_by_role("button", name="Start the project").click()
    page.wait_for_url(re.compile(r"/p/" + WISH + r"/where-next"))
    page.goto(f"{base}/#/p/{WISH}")  # the helper's tests are about the home page and the first planning
    home_heading(page).wait_for()
    return ctx, page


def move(page):
    return page.get_by_role("region", name="Your move")


def wish_line(page):
    # the heading "Start with your wish" also contains the words; anchor the locator to the line itself, singular or plural
    return move(page).get_by_text(re.compile(r"^Your wish(es)?:"))


def home_heading(page):
    """The home page's own "Old shop" heading. The sidebar shows the project name as an h4 of its own once the
    overview loads, so a page-wide heading locator can match both and fail in strict mode."""
    return page.locator(".main").get_by_role("heading", name="Old shop")


def taken(e):
    """The wish row once a planner start took it: None while the note is open or was never written."""
    rows = e.q("SELECT text, taken_at, taken_run FROM feedback_note WHERE project_id = ?", WISH)
    return rows[0] if rows and rows[0]["taken_at"] and rows[0]["taken_run"] else None


def taken_count(e):
    """How many of the project's notes a start has taken: both wishes go in as one commit, so this reads 0 or 2."""
    return len(e.q("SELECT 1 FROM feedback_note WHERE project_id = ? AND taken_at IS NOT NULL", WISH))


def planner_prompts(prompts):
    """The planner's own messages, in the order they arrived. Starting planning on a project without a test command
    also tells the lead agent (service.check_build_start), and that notice is a prompt of its own: it can land
    before or after the planner's, so a test reads the planner's messages by their opening words, never the first
    prompt in the list."""
    return [p for p in prompts if "You are the planner" in p]


def gold_buttons(page):
    """The "Your move" card's buttons whose background is the gold, as the person sees it."""
    return [b for b in move(page).get_by_role("button").all()
            if b.evaluate("e => getComputedStyle(e).backgroundColor") == GOLD]


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_the_first_planning_takes_the_wish_from_the_start_page(browser, wish_server, viewport):
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()  # the planner stays at work

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, viewport)
    try:
        wish_line(page).wait_for()  # the card shows the wish before the person presses the button
        assert WISH_TEXT in (wish_line(page).text_content() or ""), "the card does not show the wish as written"
        if viewport == PHONE:
            assert sideways(page) <= 0, f"the wish scrolls the phone page sideways at {viewport['width']} px"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0], f"the wish is not in the planner's first message: {first[0]!r}"
        assert "The person's notes:" in first[0], "the wish does not go with the start as the person's note"
        row = until(lambda: taken(e), "the wish is marked taken with its run", pump=pump(page))
        assert row["text"] == WISH_TEXT, f"the taken wish is not the text from the start page: {row['text']!r}"
        until(lambda: WISH_TEXT not in (move(page).text_content() or ""), "the wish leaves the card once taken",
              pump=pump(page))
    finally:
        close_page(page)
        ctx.close()


def test_the_build_start_notice_does_not_mask_the_wish(browser, wish_server):
    """Starting the planner on a project without a test command also tells the lead agent, and that notice is a
    prompt of its own: it can land before the planner's. This test forces the notice to land first, so the wish is
    read from the planner's own message even when the notice races it."""
    base, e, _app = wish_server
    prompts = []
    notice = asyncio.Event()

    async def planner(client, text):
        if "You are the planner" in text:
            await notice.wait()  # the planner's prompt waits until the notice has landed
        prompts.append(text)
        if "Build cannot check its work" in text:
            notice.set()
        yield init_msg()
        await asyncio.Event().wait()  # both agents stay at work

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        move(page).get_by_role("button", name="Start planning").click()
        until(lambda: prompts, "the lead's notice landed before the planner's", pump=pump(page))
        assert "Build cannot check its work" in prompts[0], \
            f"the notice did not land first: the race is not exercised: {prompts[0]!r}"
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0], f"the wish is not in the planner's first message: {first[0]!r}"
        assert "The person's notes:" in first[0], "the wish does not go with the start as the person's note"
    finally:
        close_page(page)
        ctx.close()


def test_starting_planning_without_a_wish_is_as_before(browser, wish_server):
    """No wish was written: the card shows none, the start sends no note and no ids, and the planner gets its
    prompt as before."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP, wish=None)
    try:
        button = move(page).get_by_role("button", name="Start planning")
        button.wait_for()
        assert wish_line(page).count() == 0, "the card shows a wish that was never written"
        assert move(page).get_by_role("alert").count() == 0, "the card shows an error although the notes are in"
        assert e.q("SELECT 1 AS one FROM feedback_note WHERE project_id = ?", WISH) == [], "a note exists without a wish"
        held = []
        page.route("**/planning/start", held.append)
        button.click()
        until(lambda: held, "the start was asked", pump=pump(page))
        assert '"note_ids"' not in (held[0].request.post_data or ""), \
            f"a start without a wish carries note ids: {held[0].request.post_data!r}"
        held[0].continue_()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert "The person's notes:" not in first[0], "a start without a wish carries a note section"
    finally:
        close_page(page)
        ctx.close()


def test_an_edited_wish_reaches_the_first_planning(browser, wish_server):
    """The wish is saved once, edited and then started: the planner gets the new text, and the stored note is the
    new text too."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = open_attach(browser, base, DESKTOP, WISH)
    try:
        page.get_by_role("heading", name="Your project").wait_for()
        box = page.get_by_label("What do you want next?")
        box.wait_for()
        box.fill("add the old text")
        page.get_by_role("button", name="Save note").click()
        page.get_by_text("Note saved").wait_for()
        box.fill(WISH_TEXT)  # the wish is edited before the planning starts
        page.get_by_role("button", name="Start the project").click()
        page.wait_for_url(re.compile(r"/p/" + WISH + r"/where-next"))
        page.goto(f"{base}/#/p/{WISH}")  # the card the test is about waits on the home page
        home_heading(page).wait_for()
        wish_line(page).wait_for()
        assert WISH_TEXT in (wish_line(page).text_content() or ""), "the card shows the wish before the edit"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0], f"the edited wish is not in the planner's first message: {first[0]!r}"
        assert "add the old text" not in first[0], "the wish before the edit reaches the planner"
        row = until(lambda: taken(e), "the wish is marked taken with its run", pump=pump(page))
        assert row["text"] == WISH_TEXT, f"the stored wish is not the edited text: {row['text']!r}"
    finally:
        close_page(page)
        ctx.close()


def test_the_wish_is_sent_once_when_planning_starts_twice(browser, wish_server):
    """The first start takes the wish; the planner fails; the card offers the start again; the second start sends
    no note ids, and the wish keeps naming the first run."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        raise RuntimeError("the planner fell over")

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        held = []
        page.route("**/planning/start", held.append)
        button = move(page).get_by_role("button", name="Start planning")
        button.click()
        until(lambda: held, "the first start was asked", pump=pump(page))
        assert '"note_ids"' in (held[0].request.post_data or ""), "the first start does not carry the wish"
        held[0].continue_()
        until(lambda: e.q("SELECT 1 AS one FROM run r JOIN agent a ON a.id = r.agent_id"
                          " WHERE r.project_id = ? AND a.role_id = 'planner' AND r.status = 'failed'", WISH),
              "the first planner run failed", pump=pump(page))
        move(page).get_by_text("Planning failed").wait_for()
        first = e.q("SELECT taken_run FROM feedback_note WHERE project_id = ?", WISH)[0]["taken_run"]
        until(lambda: wish_line(page).count() == 0, "the wish leaves the card once taken", pump=pump(page))
        assert button.is_enabled(), "the card does not offer the start again"
        button.click()  # the second start: the wish was sent once already
        until(lambda: len(held) > 1, "the second start was asked", pump=pump(page))
        assert '"note_ids"' not in (held[1].request.post_data or ""), \
            f"the wish is sent a second time: {held[1].request.post_data!r}"
        held[1].continue_()
        until(lambda: len(planner_prompts(prompts)) > 1, "the second planner run got its prompt", pump=pump(page))
        assert "The person's notes:" not in planner_prompts(prompts)[1], "the wish is resent as a current note"
        second = e.q("SELECT taken_run FROM feedback_note WHERE project_id = ?", WISH)[0]["taken_run"]
        assert second == first, f"the second start took the wish again: {first} then {second}"
    finally:
        close_page(page)
        ctx.close()


def test_a_failed_start_keeps_the_wish_open(browser, wish_server):
    """The seat is not signed in: the planner run fails to start. The card says so, the wish is not marked taken,
    stays on the card and the button offers the start again."""
    base, e, app = wish_server

    class NoSeat(OkAdapter):
        async def check(self, seat):
            return AuthStatus(False, "claude.ai", "no seat is signed in on this machine")

    app.state.runs.adapter = NoSeat(e.sdk)
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        button = move(page).get_by_role("button", name="Start planning")
        button.click()
        said = move(page).get_by_role("alert").locator("div")
        said.wait_for()
        assert said.inner_text() == "The planner did not start: the seat login failed"
        row = e.q("SELECT taken_at, taken_run FROM feedback_note WHERE project_id = ?", WISH)[0]
        assert row["taken_at"] is None and row["taken_run"] is None, \
            f"the wish was taken although the planner never started: {row}"
        assert wish_line(page).count() == 1, "the wish leaves the card although no planner took it"
        assert button.is_enabled(), "the card does not offer the start again"
    finally:
        close_page(page)
        ctx.close()


def test_plan_more_does_not_resend_the_taken_wish(browser, wish_server):
    """After the first planning took the wish, a later "Plan more work" does not list it as an open note and sends
    no note ids with its own text."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        raise RuntimeError("the planner fell over")

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        move(page).get_by_role("button", name="Start planning").click()
        until(lambda: planner_prompts(prompts), "the first planner run got its prompt", pump=pump(page))
        until(lambda: taken(e), "the wish is taken by the first planning", pump=pump(page))
        next_with(page, "plan_more")
        assert WISH_TEXT not in (move(page).text_content() or ""), "the taken wish is still offered as an open note"
        box = move(page).get_by_role("textbox", name=ASKED)
        box.fill("add CSV export")
        held = []
        page.route("**/planning/start", held.append)
        move(page).get_by_role("button", name="Do it").click()
        until(lambda: held, "more work was asked", pump=pump(page))
        assert '"note_ids"' not in (held[0].request.post_data or ""), \
            f"the taken wish is sent again: {held[0].request.post_data!r}"
        held[0].continue_()
        until(lambda: len(planner_prompts(prompts)) > 1, "the second planner run got its prompt", pump=pump(page))
        assert "The person's notes:" not in planner_prompts(prompts)[1], "the taken wish is resent as a current note"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_long_wish_reaches_the_first_planning_in_full(browser, wish_server, viewport):
    base, e, _app = wish_server
    wish = "pay by card " * 159 + "pay by card."  # 1920 characters: under the box's 2000, far over one screen;
    # no trailing space, because the start page strips the note before it stores it
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, viewport, wish=wish)
    try:
        wish_line(page).wait_for()
        if viewport == PHONE:
            assert sideways(page) <= 0, f"the long wish scrolls the phone page sideways at {viewport['width']} px"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert wish in first[0], "the long wish is cut on the way to the planner"
        row = until(lambda: taken(e), "the long wish is marked taken", pump=pump(page))
        assert row["text"] == wish, "the stored wish is not the whole text"
    finally:
        close_page(page)
        ctx.close()


def test_two_wishes_show_as_wishes_and_reach_the_planning(browser, wish_server):
    """Two notes from the start page: the card reads "Your wishes" and lists both, and the start sends both with it."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        e.conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at)"
                       " VALUES (?,?,'the stage lights need a cable','/attach','operator','2026-12-30T00:00:00+00:00')",
                       ("n2", WISH))
        e.conn.commit()
        page.reload()  # the person opens the page again: the card lists both notes
        home_heading(page).wait_for()
        wish_line(page).wait_for()
        card = move(page).text_content() or ""
        assert "Your wishes:" in card, f"two wishes do not read as plural on the card: {card!r}"
        assert WISH_TEXT in card and "the stage lights need a cable" in card, "the card does not list both wishes"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0] and "the stage lights need a cable" in first[0], \
            "the start does not send both wishes"
        took = until(lambda: taken_count(e) or None, "the start takes both wishes", pump=pump(page))
        assert took == 2, f"the start took {took} of the two wishes"
    finally:
        close_page(page)
        ctx.close()


def test_a_feedback_note_does_not_ride_the_first_planning(browser, wish_server):
    """A note written on another page stays out of the first planning: the card shows the wish alone, the start
    carries the wish alone, and the feedback note stays open."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        e.conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at)"
                       " VALUES (?,?,'the stage lights need a cable','/notes','operator','2026-12-30T00:00:00+00:00')",
                       ("n2", WISH))
        e.conn.commit()
        page.reload()  # the person opens the page again: the card must still show the wish alone
        home_heading(page).wait_for()
        wish_line(page).wait_for()
        card = move(page).text_content() or ""
        assert "Your wishes:" not in card, f"a feedback note reads as a wish on the card: {card!r}"
        assert "the stage lights need a cable" not in card, "the card lists a note written on another page"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0], f"the wish is not in the planner's first message: {first[0]!r}"
        assert "the stage lights need a cable" not in first[0], "a feedback note rides the first planning"
        until(lambda: taken(e), "the wish is marked taken", pump=pump(page))
        assert e.q("SELECT taken_at FROM feedback_note WHERE project_id = ? AND id = 'n2'", WISH)[0]["taken_at"] is None, \
            "the feedback note was taken although the start carries the wish alone"
    finally:
        close_page(page)
        ctx.close()


def test_the_plain_plan_card_carries_the_wish(browser, wish_server):
    """The build has its test command and no plan yet: the card is the plain plan one. It carries the wish the same
    way the setup card's button does."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        # an accepted test command takes the setup card away: the not-yet-planned card is the plain one
        e.conn.execute("INSERT INTO project_command (project_id, name, argv, set_by, set_at, created_at)"
                       " VALUES (?, 'test', '[\"true\"]', 'operator', '2026-12-30T00:00:00+00:00',"
                       " '2026-12-30T00:00:00+00:00')", (WISH,))
        e.conn.commit()
        page.reload()
        home_heading(page).wait_for()
        move(page).get_by_role("heading", name="Start planning").wait_for()
        assert WISH_TEXT in (wish_line(page).text_content() or ""), "the plain plan card drops the wish"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT in first[0], "the plain plan card starts without the wish"
        until(lambda: taken(e), "the wish is marked taken", pump=pump(page))
    finally:
        close_page(page)
        ctx.close()


def test_a_replan_card_sends_no_notes(browser, wish_server):
    """The plan exists and a note waits for the planner: the card is the replan one. It starts planning as on main —
    no wish line, no note ids — and the wish stays open for a later planning."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        # the project has a plan and an accepted test command (so the card is not the setup one), and a note waits
        e.conn.execute("INSERT INTO project_command (project_id, name, argv, set_by, set_at, created_at)"
                       " VALUES (?, 'test', '[\"true\"]', 'operator', '2026-12-30T00:00:00+00:00',"
                       " '2026-12-30T00:00:00+00:00')", (WISH,))
        e.conn.execute("INSERT INTO milestone (project_id, id, name, position) VALUES (?, 'M1', 'Core', 1)", (WISH,))
        e.conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path)"
                       " VALUES (?, 'R-1', 'M1', 'Add the shelf', 1, 's.md')", (WISH,))
        e.conn.execute("INSERT INTO held_step (project_id, step, args, held_at)"
                       " VALUES (?, 'planner_note', ?, '2026-12-30T00:00:00+00:00')",
                       (WISH, f'["{WISH}", "the shelf needs a light"]'))
        e.conn.commit()
        page.reload()  # the plan is there and a note waits: the card becomes the replan one
        home_heading(page).wait_for()
        move(page).get_by_role("heading", name="The planner has not taken your note").wait_for()
        assert wish_line(page).count() == 0, "the replan card shows the wish"
        held = []
        page.route("**/planning/start", held.append)
        button = move(page).get_by_role("button", name="Start planning")
        assert button.is_enabled(), "the replan card holds its button"
        button.click()
        until(lambda: held, "the replan start was asked", pump=pump(page))
        assert '"note_ids"' not in (held[0].request.post_data or ""), \
            f"the replan card sends note ids: {held[0].request.post_data!r}"
        held[0].continue_()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert WISH_TEXT not in first[0], "the wish rides a replan card's start"
        assert e.q("SELECT taken_at FROM feedback_note WHERE project_id = ? AND page = '/attach'", WISH)[0]["taken_at"] is None, \
            "the wish was taken although a replan card started planning"
    finally:
        close_page(page)
        ctx.close()


def test_the_start_button_waits_for_the_notes(browser, wish_server):
    """While the notes load, the first planning's button is held: a start cannot outrun the wish onto the card."""
    base, e, _app = wish_server
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        held = Held(page, "**/notes")
        page.reload()  # the card asks for the notes again: the answer waits for the test
        home_heading(page).wait_for()
        button = move(page).get_by_role("button", name="Start planning")
        # The frame's note count and the card each ask on mount and again 250 ms later. With all four in, the card
        # no longer reads the answer to its first ask.
        until(lambda: len(held) >= 4, "the frame and the card asked for the notes twice", pump=pump(page))
        assert button.is_disabled(), "the button offers a start while the notes are still loading"
        held.release()
        until(lambda: button.is_enabled() or None, "the button is free once the notes are in", pump=pump(page))
        wish_line(page).wait_for()
        assert WISH_TEXT in (wish_line(page).text_content() or ""), "the wish is missing after the notes load"
    finally:
        close_page(page)
        ctx.close()


def test_a_failed_notes_fetch_blocks_the_start(browser, wish_server):
    """The notes cannot be read: the card says so, and the button does not offer a start that would lose the wish."""
    base, e, _app = wish_server
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        page.route("**/notes", lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"detail":"the notes cannot be read"}'))
        page.reload()
        home_heading(page).wait_for()
        said = move(page).get_by_role("alert").first
        said.wait_for()
        assert "the notes cannot be read" in (said.text_content() or ""), \
            "the card does not show why the notes are missing"
        assert move(page).get_by_role("button", name="Start planning").is_disabled(), \
            "the button offers a start although the wish was never read"
    finally:
        close_page(page)
        ctx.close()


def test_an_odd_wish_reaches_the_planning_unchanged(browser, wish_server):
    """Quotes, markup and another script in the wish: the card shows them as words, the planner gets them as
    written, and the stored note is the text as typed."""
    base, e, _app = wish_server
    wish = 'pay by "card" & <b>wire</b>\néàü 中文'
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP, wish=wish)
    try:
        wish_line(page).wait_for()
        assert "<b>wire</b>" in (move(page).text_content() or ""), "the markup does not show as words on the card"
        move(page).get_by_role("button", name="Start planning").click()
        first = until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        assert '"card" & <b>wire</b>' in first[0], "quotes or markup do not reach the planner as they are"
        assert "éàü 中文" in first[0], "the wish does not reach the planner in its script"
        row = until(lambda: taken(e), "the odd wish is marked taken", pump=pump(page))
        assert row["text"] == wish, f"the stored wish is not the text as written: {row['text']!r}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_wish_card_screenshots(browser, wish_server, viewport):
    """The card with the wish, and the card after the start took it: the test always runs, the PNGs are written
    only when MOSHPIT_SHOTS points at a folder."""
    out = Path(SHOTS) if SHOTS else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, viewport)
    try:
        wish_line(page).wait_for()
        if out:
            page.screenshot(path=str(out / f"1-home-wish-{tag}.png"), full_page=True)
        move(page).get_by_role("button", name="Start planning").click()
        until(lambda: prompts, "the planner got its prompt", pump=pump(page))
        until(lambda: WISH_TEXT not in (move(page).text_content() or ""), "the wish leaves the card once taken",
              pump=pump(page))  # the start took it: the card no longer shows a wish it will plan
        if out:
            page.screenshot(path=str(out / f"2-home-started-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


def test_the_wish_card_heads_with_the_wish_and_says_the_plain_words(browser, wish_server):
    """Before planning the card heads with the wish and carries the plain words for the missing test command: no
    role is named and no retry is promised, because the words say where to accept or type the command."""
    base, e, _app = wish_server
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        move(page).get_by_role("heading", name="Start with your wish").wait_for()
        text = move(page).text_content() or ""
        assert NEW_WORDS in text, f"the card does not carry the plain words: {text!r}"
        assert "Set test_command in project.yaml" not in text, "the old words are still on the card"
        assert "(role:" not in text and "retry the review" not in text, "the old role or retry words are on the card"
    finally:
        close_page(page)
        ctx.close()


def test_the_wish_card_shows_one_gold_button_with_the_wish_above(browser, wish_server):
    """With a wish and no planning yet, the card's one gold button is "Start planning" and the wish sits above it;
    the button to the commands section is outlined beside it."""
    base, e, _app = wish_server
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        to_commands = move(page).get_by_role("button", name="Show the command")
        to_commands.wait_for()  # the card's words name the section, so the button to it is there
        assert to_commands.evaluate("e => getComputedStyle(e).backgroundColor") != GOLD, \
            "the button to the commands shares the card's gold"
        golds = gold_buttons(page)
        assert len(golds) == 1 and "Start planning" in (golds[0].text_content() or ""), \
            f"the card shows {len(golds)} gold buttons, not the one that starts the planning"
        wish_box, button_box = wish_line(page).bounding_box(), golds[0].bounding_box()
        assert wish_box["y"] + wish_box["height"] <= button_box["y"], \
            f"the wish (y {wish_box['y']}) does not sit above the button (y {button_box['y']})"
    finally:
        close_page(page)
        ctx.close()


def test_the_started_card_keeps_its_heading_and_outlines_sync(browser, wish_server):
    """Planning has started and the project still has no test command: the card keeps its heading, carries the plain
    words, and its Sync button is outlined, because the gold belongs to the button that starts the work."""
    base, e, _app = wish_server
    prompts = []

    async def planner(client, text):
        prompts.append(text)
        yield init_msg()
        await asyncio.Event().wait()  # the planner stays at work

    e.sdk.behavior = planner
    ctx, page = start_project(browser, base, DESKTOP)
    try:
        wish_line(page).wait_for()
        move(page).get_by_role("button", name="Start planning").click()
        until(lambda: planner_prompts(prompts), "the planner got its prompt", pump=pump(page))
        sync = move(page).get_by_role("button", name="Sync the project")
        sync.wait_for()  # planning is busy and no test command is accepted: the card is the setup one again
        move(page).get_by_role("heading", name="Build cannot check its work yet").wait_for()
        assert NEW_WORDS in (move(page).text_content() or ""), "the started card does not carry the plain words"
        assert sync.evaluate("e => getComputedStyle(e).backgroundColor") != GOLD, "Sync is the card's gold button"
    finally:
        close_page(page)
        ctx.close()