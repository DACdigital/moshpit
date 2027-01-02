"""The waiting passes on the project home page: they stand above the sections that load late, and a button of a pass
stays where it first shows, on a phone, a tablet and a desktop.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.test_ui_card_buttons import DISPLAY_FONT, HOLD_FONT_LIMIT, SIZES, TITLE_FONT, wide_fallback
from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page, pump
from tests.waiting import until

PROJECT = rf"/v1/projects/{DEMO_ID}"
# name: (the request, what the page draws from its answer)
ABOVE = {"next": (rf"{PROJECT}/next$", 'section[aria-label="Your move"]'),
         "overview": (r"/v1/overview$", ".sandbox-warn"),
         "inbox": (rf"{PROJECT}/inbox$", 'p.note[role="note"]')}
ELSEWHERE = {"meter": r"/v1/usage/meter$", "commands": rf"{PROJECT}/commands$",
             "dispatcher": rf"{PROJECT}/build/dispatcher$", "advisor": rf"{PROJECT}/advisor$"}
LATE = {name: re.compile(found[0]) for name, found in ABOVE.items()} | {n: re.compile(p) for n, p in ELSEWHERE.items()}


def _answer(name, route):
    """The server's answer, with what makes a section taller."""
    if name == "overview":
        warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
        route.fulfill(json=route.fetch().json() | {"sandbox": warning})
    elif name == "next":
        stalled = [{"id": "T-9", "title": "A task that does not move", "status": "building", "hint": "no run",
                    "minutes": 30}]
        route.fulfill(json=route.fetch().json() | {"progress": {"done": 1, "total": 4}, "stalled": stalled})
    elif name == "meter":
        route.fulfill(json={"seats": [{"seat": "default", "stale": True, "age_s": 4000}]})
    else:
        route.continue_()


def _ask(tmp_path):
    """An open business question: the page says above the passes whether the work waits for it."""
    conn = db.connect(tmp_path / "db" / "m.db")
    try:
        approvals.raise_gate(conn, EventBus(), DEMO_ID, "question", "PO: colour?",
                             payload={"question": "Which colour?", "blocking": False, "recommendation": "Blue"})
    finally:
        conn.close()


def _drawn(page):
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def _open_holding(page, url, names):
    """Open the home page with these answers held back, and wait until the list of passes is in."""
    held, released = {name: [] for name in names}, set()

    def hold(name):  # once released, a later request is answered at once: none is left waiting
        page.route(LATE[name], lambda r: _answer(name, r) if name in released else held[name].append(r))

    for name in names:
        hold(name)
    with page.expect_response("**/approvals?*") as listed:
        page.goto(f"{url}/#/p/{DEMO_ID}")
    listed.value.finished()
    page.locator(".side .ver" if "overview" not in names else "h1").first.wait_for(state="attached")
    _drawn(page)
    return held, released


def _release(page, held, released, name):
    assert held[name], f"the page did not ask for the {name}"
    with page.expect_response(LATE[name]) as answer:
        released.add(name)
        for route in held[name]:
            _answer(name, route)
    answer.value.finished()
    if name in ABOVE:
        page.locator(ABOVE[name][1]).wait_for()
    _drawn(page)


def _approve(page):
    return page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Approve")


def _place(page):
    """Where Approve of the merge pass is in the page; None while it is not there."""
    button = _approve(page)
    return button.evaluate("e => e.getBoundingClientRect().top + window.scrollY") if button.count() else None


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("last", ABOVE)
def test_a_button_of_a_pass_does_not_move_when_late_data_arrives(browser, served, tmp_path, last, size):  # noqa: F811
    url, _ = served
    _ask(tmp_path)
    page = browser.new_page(viewport=SIZES[size])
    try:
        held, released = _open_holding(page, url, LATE)
        seen = [_place(page)]
        for name in [*sorted(ABOVE, key=lambda n: n == last), *ELSEWHERE]:
            _release(page, held, released, name)
            seen.append(_place(page))
        assert seen[-1] is not None
        assert [place for place in seen if place not in (None, seen[-1])] == []
        _approve(page).scroll_into_view_if_needed()
        page.screenshot(path=tmp_path / f"home-passes-{size}.png")
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_the_passes_stand_above_the_other_sections(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.goto(f"{url}/#/p/{DEMO_ID}")
        _approve(page).wait_for()
        order = page.locator("h2.sec").all_inner_texts()
        titles = [t.split("\n")[0].lower() for t in order]
        assert titles[0].startswith("backstage passes waiting"), titles
        move = page.locator('section[aria-label="Your move"]').bounding_box()
        assert move["y"] < page.locator("h2.sec").first.bounding_box()["y"]
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("hung", ABOVE)
def test_a_person_can_see_the_passes_when_an_answer_never_comes(browser, served, hung, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held, released = _open_holding(page, url, [hung])
        way_out = page.get_by_role("button", name="Show approvals now")
        way_out.wait_for()
        assert _approve(page).count() == 0
        way_out.click()
        _approve(page).wait_for()
        assert way_out.count() == 0 and held[hung]
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_the_passes_show_when_the_data_above_cannot_be_loaded(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        for name in ABOVE:
            page.route(LATE[name], lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{url}/#/p/{DEMO_ID}")
        _approve(page).wait_for()
        assert page.get_by_role("button", name="Show approvals now").count() == 0
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_no_pass_waiting_leaves_no_empty_box(browser, served, tmp_path, size):  # noqa: F811
    url, _ = served
    conn = db.connect(tmp_path / "db" / "m.db")
    conn.execute("UPDATE approval SET status = 'withdrawn' WHERE project_id = ?", (DEMO_ID,))
    conn.commit()
    conn.close()
    page = browser.new_page(viewport=SIZES[size])
    try:
        with page.expect_response("**/approvals?*") as listed:
            page.goto(f"{url}/#/p/{DEMO_ID}")
        listed.value.finished()
        page.locator('section[aria-label="Your move"]').wait_for()
        _drawn(page)
        assert page.get_by_role("heading", name=re.compile("Backstage passes")).count() == 0
        assert page.get_by_text("No passes waiting").count() == 0 and page.locator("article.pass").count() == 0
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_a_list_of_passes_that_cannot_be_loaded_says_so(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        page.route("**/approvals?waiting*", lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.get_by_text("Could not load passes.").wait_for()
    finally:
        close_page(page)


def _next_fails_then_hangs(page):
    """The first request for the next step fails; each later one stays without an answer."""
    seen = []

    def answer(route):
        seen.append(route)
        if len(seen) == 1:
            route.fulfill(status=500, body="no")

    page.route(LATE["next"], answer)
    return seen


def _wait_until(page, ready, observe=None, what="the page asked again"):
    # the page asks again from inside the browser: one pump per poll keeps the route handlers running (tests/waiting.py)
    until(ready, what, pump=pump(page), observe=observe)


@pytest.mark.parametrize("size", SIZES)
def test_the_passes_stay_while_a_next_step_that_failed_is_asked_again(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        seen = _next_fails_then_hangs(page)
        page.goto(f"{url}/#/p/{DEMO_ID}")
        _wait_until(page, lambda: len(seen) > 1, observe=lambda: len(seen))  # the page asked again
        _approve(page).wait_for()
        _drawn(page)
        assert page.get_by_role("button", name="Show approvals now").count() == 0
        during = _place(page)
        with page.expect_response(LATE["next"]) as answered:
            seen[1].fulfill(status=500, body="no")
        answered.value.finished()
        _drawn(page)
        assert _place(page) == during  # nothing above the passes came and went with that request
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_a_half_written_note_stays_while_the_next_step_cannot_be_loaded(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        seen, hang = [], []  # each request for the next step fails, until the answers stop coming

        def answer(route):
            seen.append(route)
            if not hang:
                route.fulfill(status=500, body="no")

        page.route(LATE["next"], answer)
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.locator("article.pass", has_text="Merge task T-2").get_by_role("button", name="Ask for changes").click()
        note = page.get_by_role("dialog").get_by_label("Note")
        note.fill("Half a note")
        hang.append(True)
        asked = len(seen)
        passes = page.request.get(f"{url}/v1/projects/{DEMO_ID}/approvals?waiting=true&inbox=false").json()["items"]
        other = next(a for a in passes if "Merge task T-2" not in a["title"])
        done = page.request.post(f"{url}/v1/projects/{DEMO_ID}/approvals/{other['id']}/decide",
                                 data={"outcome": "withdraw"})
        assert done.ok, done.text()
        _wait_until(page, lambda: len(seen) > asked, observe=lambda: len(seen))  # the event made the page ask again
        _drawn(page)
        assert note.count() == 1 and note.input_value() == "Half a note"
    finally:
        close_page(page)


@pytest.mark.parametrize("size", SIZES)
def test_nothing_about_passes_shows_before_the_list_is_in(browser, served, size):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES[size])
    try:
        held, released = [], []  # once released, a later request goes on at once: none is left waiting
        page.route("**/approvals?waiting*", lambda r: r.continue_() if released else held.append(r))
        page.goto(f"{url}/#/p/{DEMO_ID}")
        page.locator('section[aria-label="Your move"]').wait_for()
        _wait_until(page, lambda: held, observe=lambda: len(held), what="the first request was held")
        _drawn(page)
        assert page.get_by_role("heading", name=re.compile("Backstage passes")).count() == 0
        released.append(True)
        for route in held:
            route.continue_()
        _approve(page).wait_for()
    finally:
        close_page(page)


def test_a_pass_waits_for_its_title_font_and_the_rest_of_home_does_not(browser, served):  # noqa: F811
    url, _ = served
    page = browser.new_page(viewport=SIZES["phone"])
    font = []
    try:
        page.add_init_script(HOLD_FONT_LIMIT)
        page.route("**/assets/*.css", wide_fallback)
        page.route(TITLE_FONT, font.append)
        with page.expect_response("**/approvals?*") as listed, page.expect_response("**/v1/overview") as overview:
            page.goto(f"{url}/#/p/{DEMO_ID}")
        listed.value.finished()
        overview.value.finished()
        page.locator(ABOVE["next"][1]).wait_for()  # the rest of the page is there
        _drawn(page)
        seen = [_place(page)]
        assert font, "the page did not ask for the font of the title"
        for route in font:
            route.continue_()
        _approve(page).wait_for()
        page.wait_for_function("document.fonts.status === 'loaded'")
        _drawn(page)
        seen.append(_place(page))
        assert [place for place in seen if place not in (None, seen[-1])] == []
    finally:
        close_page(page)


def _open_with_heading_font_held(browser, url, size, font):
    """Home with every answer in and the font of its headings held in `font`."""
    page = browser.new_page(viewport=SIZES[size])
    page.add_init_script(HOLD_FONT_LIMIT)
    page.route(DISPLAY_FONT, font.append)
    with page.expect_response("**/approvals?*") as listed, page.expect_response("**/v1/overview") as overview:
        page.goto(f"{url}/#/p/{DEMO_ID}")
    listed.value.finished()
    overview.value.finished()
    page.locator(ABOVE["next"][1]).wait_for()
    page.get_by_role("heading", name="Backstage passes waiting").wait_for()  # drawn with the passes, or with their wait
    # The card's own faces are in: what still holds the passes back is the heading font and nothing else.
    page.wait_for_function("""['400 16px Barlow', '700 16px Barlow', '600 14px "Barlow Condensed"',
        '700 14px "Barlow Condensed"'].every(face => document.fonts.check(face))""")
    _drawn(page)
    assert font, "the page did not ask for the font of the headings"
    return page


@pytest.mark.parametrize("size", ["laptop", "desktop"])  # where the late font moves what stands above the passes
def test_a_pass_waits_for_the_heading_font(browser, served, size):  # noqa: F811
    url, _ = served
    font = []
    page = _open_with_heading_font_held(browser, url, size, font)
    try:
        assert _place(page) is None  # a card shown now would move when the headings change their font
        for route in font:
            route.continue_()
        _approve(page).wait_for()
    finally:
        close_page(page)


def test_a_heading_font_that_never_answers_holds_the_passes_only_to_the_limit(browser, served):  # noqa: F811
    url, _ = served
    page = _open_with_heading_font_held(browser, url, "desktop", [])
    try:
        page.get_by_role("button", name="Show approvals now").wait_for()
        assert _place(page) is None
        page.evaluate("window.fontLimit.forEach(run => run())")
        _approve(page).wait_for()
    finally:
        close_page(page)
