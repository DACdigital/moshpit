"""The "Where next?" page: what a person reaches after signing or skipping the reading of a project that came in
with its code. The lead proposes directions from what it read, or splits the person's own wish into milestones;
ticking a row keeps it as a milestone, in the person's order, through the roadmap's future-milestone route. The
drawings are lead-notes/screens/323-existing/3-where-next-{390,1280}.png and 4-own-wish-{390,1280}.png. Never a
real model: the fake SDK's lead answers a directions question after a short pause, so the page can show its waiting
state before the answer lands."""

import asyncio
import os
import re
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from moshpit import built_store, db
from moshpit.flow import reading
from tests.conftest import init_repo, run_git
from tests.flow_env import Script
from tests.run_env import Env
from tests.test_built_routes import _rows
from tests.test_ui_attached_page import sideways
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.test_ui_resume import DIST
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import until

DESKTOP = {"width": 1280, "height": 900}
PID = "invoice-desk"
OLD = "old-shop"
SHOTS = os.environ.get("MOSHPIT_SHOTS")
PAUSE = 0.75  # the fake lead's pause before it answers: the page's waiting state has a window to be seen in

# What the fake lead proposes when the person asks for directions, and splits into milestones for a wish. Every
# suggested direction cites the one built line the fixture signs, so its source chip names that line.
SUGGESTED = [
    {"name": "Make the payment import safe",
     "goal": "It moves money data and has no tests. A wrong bank file is taken without a warning.",
     "features": ["Bank file check", "Error warnings"], "sources": ["L-1"]},
    {"name": "Finish dark mode",
     "goal": "The pull request is almost done: 2 pages and the review are missing.",
     "features": ["Toggle", "Saved choice"], "sources": ["L-1"]},
    {"name": "Remind customers who have not paid",
     "goal": "The data is there, and 3 of your 9 issues ask for it.",
     "features": ["Reminder e-mail"], "sources": ["L-1"]},
    {"name": "One format for all dates",
     "goal": "Two formats already caused 2 reported faults.",
     "features": [], "sources": ["L-1"]},
    {"name": "Remove the monthly report",
     "goal": "You said that nobody uses it.",
     "features": [], "sources": ["L-1"]},
]
WISH_MILES = [
    {"name": "Pay an invoice by card",
     "goal": "Fits into the existing payments part. Needs an account at a card service, which you have to open.",
     "features": ["Card form"], "sources": []},
    {"name": "A month page for the accountant",
     "goal": "The data is there. One new page, only for people with the accountant role.",
     "features": ["Month list"], "sources": []},
]
NOTHING_READ = "there is no signed What's built to suggest from; write what you want"
WISH_TEXT = "Customers should be able to pay by card. And our accountant needs a page with all invoices of a month."


@pytest.fixture
def where_server(tmp_path, repo, monkeypatch):
    """A real server and browser, a fake SDK. `invoice-desk` came in with its code, was read and signed; `old-shop`
    skipped the reading, so it has no signed page to suggest from. The lead answers a "Where next?" question after a
    short pause, so the page can show its waiting state."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    e = Env(tmp_path, repo, monkeypatch)
    code = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    (code / "app.py").write_text("print('toy')\n")
    run_git(code, "add", "app.py")
    run_git(code, "commit", "-q", "-m", "the app")
    old = init_repo(tmp_path.parent / f"{tmp_path.name}-old")

    script = Script(e.sdk)

    async def lead(client, text, tools):
        if "Where next?" not in text:
            return
        request = text.split('request "')[-1].split('"')[0]
        await asyncio.sleep(PAUSE)
        found = WISH_MILES if "Split this wish" in text else SUGGESTED
        await tools.directions_write(request, [dict(d) for d in found])

    script.on["lead"] = lead

    app = create_app(e.db_path, ui_dist=DIST)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, True
    with serve(app) as base:
        # the sign and skip routes are for the operator's UI: they want the Sec-Fetch-Site a browser always sends
        with httpx.Client(base_url=base, trust_env=False, headers={"sec-fetch-site": "same-origin"}) as c:
            assert c.post("/v1/attach", json={"name": "Invoice desk", "repo_path": str(code)}).status_code == 201
            _rows(e.db_path, code)
            conn = db.connect(e.db_path)
            try:
                db.begin_write(conn)
                conn.execute("UPDATE project SET current_phase = 'build'")
                reading.new_reading(conn, PID, "a" * 40, 10, [("app", ["app.py"], "read")])
                conn.execute("UPDATE reading SET state = 'done'")
                built_store.add_line(conn, PID, "What it is", "A toy that prints.", "reader", "a" * 40)
                conn.commit()
            finally:
                conn.close()
            assert c.post(f"/v1/attach/{PID}/built/sign", json={"version": 1}).status_code == 201
            # old-shop: an attach row in 'looking', then the skip, so it is 'skipped' with no signed page to read from
            sha = run_git(old, "rev-parse", "HEAD").strip()
            conn = db.connect(e.db_path)
            try:
                conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                             " VALUES (?,?,?,?,?,?,'2026-12-30T00:00:00+00:00')",
                             (OLD, "Old shop", str(old), "looking", "main", sha))
                conn.commit()
            finally:
                conn.close()
            assert c.post(f"/v1/attach/{OLD}/skip").status_code == 201
        yield base, e, script
    e.close()


def open_where(browser, base, viewport, pid=PID):
    """Open the Where next? page, the way open_attach opens the attached folder's page."""
    touch = viewport["width"] < 500
    ctx = browser.new_context(viewport=viewport, is_mobile=touch, has_touch=touch)
    page = ctx.new_page()
    page.goto(f"{base}/#/p/{pid}/where-next")
    return ctx, page


def where_heading(page):
    return page.locator(".main").get_by_role("heading", name="Where next?")


def kept_names(page):
    return page.get_by_role("region", name="Your next milestones").locator("ol li b")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_page_opens_with_the_choice_and_nothing_kept(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        main = page.locator(".main")
        expect(main.get_by_text("Choose what moshpit works on")).to_be_visible()
        # the step bar: Read and What's built are done, Where next is the step being taken
        steps = page.locator("ol.built-steps li")
        expect(steps).to_have_count(5)
        assert "ok" in (steps.nth(0).get_attribute("class") or "")
        assert "ok" in (steps.nth(1).get_attribute("class") or "")
        current = steps.nth(2)
        assert "on" in (current.get_attribute("class") or "")
        assert current.get_attribute("aria-current") == "step"
        # the two ways to choose, suggest lit
        bar = page.locator(".ch")
        expect(bar.get_by_role("button", name="Suggest directions")).to_have_attribute("aria-pressed", "true")
        expect(bar.get_by_role("button", name="I know what I want")).to_have_attribute("aria-pressed", "false")
        # the lead's card waits for the question; its button asks
        card = page.get_by_role("region", name="Directions from the lead")
        expect(card).to_be_visible()
        expect(card.get_by_text("The lead proposes directions from what it read. You pick, and nothing is built until you do.")).to_be_visible()
        # nothing is kept yet
        kept = page.get_by_role("region", name="Your next milestones")
        expect(kept.get_by_text("Nothing kept yet.")).to_be_visible()
        expect(kept.locator("ol li")).to_have_count(0)
        expect(kept.get_by_text("You can change the order.")).to_be_visible()
        expect(page.get_by_role("button", name="Start", exact=True)).to_be_disabled()
        # the roadmap link in the menu is the one lit, as the drawing shows. A CSS locator, not a role locator: on
        # the phone the menu is a closed drawer (visibility: hidden), and a role locator does not reach into it.
        link = page.locator('nav[aria-label="Project invoice-desk"] a[title^="Roadmap"]')
        assert "on" in (link.get_attribute("class") or "")
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_lead_suggests_directions_from_what_it_read(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        expect(card.get_by_role("status")).to_contain_text("The lead is writing directions…")
        expect(card.get_by_role("heading", name="5 directions from the lead")).to_be_visible(timeout=15_000)
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        # the first row: name, goal, how many rough features, and the line it was read from
        first = rows.nth(0)
        expect(first.locator("b")).to_have_text("Make the payment import safe")
        expect(first.locator(".wy")).to_have_text("It moves money data and has no tests. A wrong bank file is taken without a warning.")
        expect(first.locator(".mt .sx")).to_have_text("2 rough features")
        chip = first.locator(".wn-src")
        expect(chip).to_have_text("L-1")
        expect(chip).to_have_attribute("title", "A toy that prints.")
        # a row with no features yet says so
        expect(rows.nth(3).locator(".mt .sx")).to_have_text("no rough features yet")
        expect(card.get_by_role("button", name="Suggest others")).to_be_visible()
        # the suggestions alone keep nothing
        expect(kept_names(page)).to_have_count(0)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_ticking_keeps_milestones_in_the_person_s_order(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        # tick the second, then the first: the kept list follows the person's order, not the lead's
        rows.nth(1).get_by_role("checkbox", name="Keep Finish dark mode").check()
        rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe").check()
        expect(kept_names(page)).to_have_text(["Finish dark mode", "Make the payment import safe"], timeout=15_000)
        names = [r["name"] for r in e.q("SELECT name FROM milestone WHERE project_id = ? ORDER BY position", PID)]
        assert names == ["Finish dark mode", "Make the payment import safe"], names
        # the goal shows under each kept name
        expect(page.get_by_role("region", name="Your next milestones").locator("ol li .mu").first).to_have_text(
            "The pull request is almost done: 2 pages and the review are missing.")
        # untick the first kept: it goes away, the rest keep their order
        rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe").uncheck()
        expect(kept_names(page)).to_have_text(["Finish dark mode"], timeout=15_000)
        names = [r["name"] for r in e.q("SELECT name FROM milestone WHERE project_id = ? ORDER BY position", PID)]
        assert names == ["Finish dark mode"], names
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_suggest_others_asks_again_and_keeps_what_is_kept(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        rows.nth(1).get_by_role("checkbox", name="Keep Finish dark mode").check()
        expect(kept_names(page)).to_have_text(["Finish dark mode"], timeout=15_000)
        # ask again: the card waits, then proposes; what was kept stays kept and still ticked
        card.get_by_role("button", name="Suggest others").click()
        expect(card.get_by_role("status")).to_contain_text("The lead is writing directions…")
        expect(card.get_by_role("heading", name="5 directions from the lead")).to_be_visible(timeout=15_000)
        expect(rows).to_have_count(5, timeout=15_000)
        expect(rows.nth(1).get_by_role("checkbox", name="Keep Finish dark mode")).to_be_checked()
        expect(kept_names(page)).to_have_text(["Finish dark mode"])
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_wish_is_split_into_milestones(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        bar = page.locator(".ch")
        wish_btn = bar.get_by_role("button", name="I know what I want")
        wish_btn.click()
        expect(wish_btn).to_have_attribute("aria-pressed", "true")
        box = page.get_by_role("region", name="What do you want?")
        ask_btn = box.get_by_role("button", name="Ask the lead")
        expect(ask_btn).to_be_disabled()  # an empty wish asks nothing
        box.get_by_role("textbox").fill(WISH_TEXT)
        expect(ask_btn).to_be_enabled()
        ask_btn.click()
        expect(box.get_by_role("status")).to_contain_text("The lead is splitting your wish into milestones…")
        expect(page.get_by_role("heading", name="The lead understood 2 milestones")).to_be_visible(timeout=15_000)
        rows = page.locator("label.wn-row")
        expect(rows).to_have_count(2, timeout=15_000)
        # a wish names no line it was read from, so no source chip
        expect(rows.nth(0).locator(".wn-src")).to_have_count(0)
        # the wish page has no "Add your own" box
        expect(page.get_by_role("region", name="Add your own")).to_have_count(0)
        # ticking still keeps
        rows.nth(0).get_by_role("checkbox", name="Keep Pay an invoice by card").check()
        expect(kept_names(page)).to_have_text(["Pay an invoice by card"], timeout=15_000)
    finally:
        close_page(page)
        ctx.close()


def test_a_skipped_project_is_told_to_write_what_it_wants(browser, where_server):
    base, e, script = where_server
    ctx, page = open_where(browser, base, DESKTOP, OLD)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        alert = card.get_by_role("alert")
        expect(alert).to_contain_text(NOTHING_READ, timeout=15_000)
        alert.get_by_role("button", name="Write what you want").click()
        # the page moves to the wish, ready for the person to write it
        expect(page.locator(".ch").get_by_role("button", name="I know what I want")).to_have_attribute("aria-pressed", "true")
        expect(page.get_by_role("region", name="What do you want?")).to_be_visible()
    finally:
        close_page(page)
        ctx.close()


def test_add_your_own_keeps_a_milestone_of_the_person_s_words(browser, where_server):
    base, e, script = where_server
    ctx, page = open_where(browser, base, DESKTOP)
    try:
        where_heading(page).wait_for()
        add = page.get_by_role("region", name="Add your own")
        own_btn = add.get_by_role("button", name="Add to the list")
        expect(own_btn).to_be_disabled()
        field = add.get_by_role("textbox")
        field.fill("Customers should be able to pay by card.")
        expect(own_btn).to_be_enabled()
        own_btn.click()
        expect(kept_names(page)).to_have_text(["Customers should be able to pay by card."], timeout=15_000)
        expect(field).to_have_value("")
        names = [r["name"] for r in e.q("SELECT name FROM milestone WHERE project_id = ? ORDER BY position", PID)]
        assert names == ["Customers should be able to pay by card."], names
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_page_fits_the_screen(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe").check()
        expect(kept_names(page)).to_have_text(["Make the payment import safe"], timeout=15_000)
        assert sideways(page) <= 0, "the page scrolls sideways"
        if viewport["width"] < 500:
            small = page.evaluate("""() => [...document.querySelectorAll('main button, header button, nav button, nav a, select')]
              .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && (r.height < 44 || r.width < 44) })
              .map(e => e.tagName + ' ' + (e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 20))""")
            assert small == [], f"small touch targets {small}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_start_goes_to_the_roadmap_once_something_is_kept(browser, where_server, viewport):
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        start = page.get_by_role("button", name="Start", exact=True)
        expect(start).to_be_disabled()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        expect(start).to_be_disabled()  # suggestions alone keep nothing
        rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe").check()
        expect(start).to_be_enabled(timeout=15_000)
        start.click()
        page.wait_for_url(re.compile(r"/p/" + PID + r"/roadmap"))
        page.locator(".main").get_by_role("heading", name="Roadmap").wait_for()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_where_next_screenshots(browser, where_server, viewport):
    out = Path(SHOTS) if SHOTS else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe").check()
        rows.nth(1).get_by_role("checkbox", name="Keep Finish dark mode").check()
        expect(kept_names(page)).to_have_count(2, timeout=15_000)
        if out:
            page.screenshot(path=str(out / f"3-where-next-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_own_wish_screenshots(browser, where_server, viewport):
    out = Path(SHOTS) if SHOTS else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    tag = "390" if viewport["width"] < 500 else "1280"
    base, e, script = where_server
    ctx, page = open_where(browser, base, viewport)
    try:
        where_heading(page).wait_for()
        page.locator(".ch").get_by_role("button", name="I know what I want").click()
        box = page.get_by_role("region", name="What do you want?")
        box.get_by_role("textbox").fill(WISH_TEXT)
        box.get_by_role("button", name="Ask the lead").click()
        expect(page.get_by_role("heading", name="The lead understood 2 milestones")).to_be_visible(timeout=15_000)
        rows = page.locator("label.wn-row")
        expect(rows).to_have_count(2, timeout=15_000)
        rows.nth(0).get_by_role("checkbox", name="Keep Pay an invoice by card").check()
        rows.nth(1).get_by_role("checkbox", name="Keep A month page for the accountant").check()
        expect(kept_names(page)).to_have_count(2, timeout=15_000)
        if out:
            page.screenshot(path=str(out / f"4-own-wish-{tag}.png"), full_page=True)
    finally:
        close_page(page)
        ctx.close()


def test_a_planned_milestone_is_not_a_kept_next_milestone(browser, where_server):
    """A milestone the planner wrote, with its items, is not kept for later: the kept list shows only the future
    milestones, and a planned one never leaks into it."""
    base, e, script = where_server
    conn = db.connect(e.db_path)
    try:
        db.begin_write(conn)
        conn.execute("INSERT INTO milestone (project_id, id, name, position, goal, features)"
                     " VALUES (?, 'M90', 'Ship the first invoice page', 0, 'The planner wrote it.', '[]')", (PID,))
        conn.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, position, title, spec_path)"
                     " VALUES (?, 'I90', 'M90', 1, 'Write the page', '')", (PID,))
        conn.commit()
    finally:
        conn.close()
    ctx, page = open_where(browser, base, DESKTOP)
    try:
        where_heading(page).wait_for()
        expect(kept_names(page)).to_have_count(0)
        expect(page.get_by_role("region", name="Your next milestones").get_by_text("Nothing kept yet.")).to_be_visible()
        assert "Ship the first invoice page" not in (page.locator(".main").text_content() or ""), \
            "a planned milestone leaks into the kept list"
    finally:
        close_page(page)
        ctx.close()


def test_a_wish_already_held_opens_the_wish_side_filled(browser, where_server):
    """A project whose wish the server already holds opens with the wish side lit and the wish in the field."""
    base, e, script = where_server
    with httpx.Client(base_url=base, trust_env=False, headers={"sec-fetch-site": "same-origin"}) as c:
        assert c.post(f"/v1/projects/{PID}/directions", json={"wish": WISH_TEXT}).status_code == 202
        # the fake lead answers after its pause: wait for the answer, not for a fixed time
        until(lambda: c.get(f"/v1/projects/{PID}/directions").json()["answered"], "the lead answered the wish",
              observe=lambda: c.get(f"/v1/projects/{PID}/directions").json())
    ctx, page = open_where(browser, base, DESKTOP)
    try:
        where_heading(page).wait_for()
        bar = page.locator(".ch")
        expect(bar.get_by_role("button", name="I know what I want")).to_have_attribute("aria-pressed", "true")
        box = page.get_by_role("region", name="What do you want?")
        expect(box.get_by_role("textbox")).to_have_value(WISH_TEXT)
        expect(page.get_by_role("heading", name="The lead understood 2 milestones")).to_be_visible(timeout=15_000)
    finally:
        close_page(page)
        ctx.close()


def test_a_refused_keep_shows_the_text_and_reverts_the_tick(browser, where_server):
    """A keep the server refuses, because the project is not in Build, shows its text and puts the tick back."""
    base, e, script = where_server
    conn = db.connect(e.db_path)
    try:
        db.begin_write(conn)
        conn.execute("UPDATE project SET current_phase = 'planning' WHERE id = ?", (PID,))
        conn.commit()
    finally:
        conn.close()
    ctx, page = open_where(browser, base, DESKTOP)
    try:
        where_heading(page).wait_for()
        card = page.get_by_role("region", name="Directions from the lead")
        card.get_by_role("button", name="Suggest directions").click()
        rows = card.locator("label.wn-row")
        expect(rows).to_have_count(5, timeout=15_000)
        box = rows.nth(0).get_by_role("checkbox", name="Keep Make the payment import safe")
        box.check()
        alert = page.get_by_role("region", name="Add your own").get_by_role("alert")
        expect(alert).to_contain_text("only once the project is in Build", timeout=15_000)
        expect(box).not_to_be_checked()
    finally:
        close_page(page)
        ctx.close()


def test_an_own_line_over_80_characters_is_kept_under_its_first_80(browser, where_server):
    """The kept milestone's name is the first line of the person's words, capped at the 80 the future route allows;
    the whole text is the goal."""
    base, e, script = where_server
    long = ("Customers should be able to pay by card even when the bank's site is down at night, and the receipt"
            " must arrive by e-mail.")
    assert len(long) > 80
    ctx, page = open_where(browser, base, DESKTOP)
    try:
        where_heading(page).wait_for()
        add = page.get_by_role("region", name="Add your own")
        field = add.get_by_role("textbox")
        field.fill(long)
        add.get_by_role("button", name="Add to the list").click()
        expect(kept_names(page)).to_have_text([long[:80]], timeout=15_000)
        expect(page.get_by_role("region", name="Add your own").get_by_role("alert")).to_have_count(0)
    finally:
        close_page(page)
        ctx.close()