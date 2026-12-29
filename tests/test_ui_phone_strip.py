"""On a phone there is no top bar: a strip above the bottom menu says what runs and what waits, shows the mode and stops
everything, and a panel slides up from it with the rest. Wide screens keep the top bar.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from tests.test_ui_merge_result import served  # noqa: F401  (fixture)
from tests.test_ui_sign_checks import browser  # noqa: F401  (fixture)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page, pump
from tests.waiting import until

PHONE = {"width": 390, "height": 844}
AUTONOMY = f"**/v1/projects/{DEMO_ID}/autonomy"


@pytest.fixture
def open_at(browser, served):  # noqa: F811
    pages = []

    def open_page(where=f"/p/{DEMO_ID}", size=PHONE, before=None):
        page = browser.new_page(viewport=size)
        pages.append(page)
        if before:
            before(page)
        page.goto(f"{served[0]}/#{where}")
        page.locator("main.content .page > *").first.wait_for()
        return page

    yield open_page
    for page in pages:
        close_page(page)


def strip(page):
    return page.get_by_role("button", name="Show controls")


def panel(page):
    return page.get_by_role("dialog", name="Controls")


def opened(page):
    strip(page).click()
    panel(page).wait_for()
    # the slide is done
    page.wait_for_function("getComputedStyle(document.querySelector('.phone-panel')).transform === 'none'")
    return panel(page)


def mode(page, name):
    return panel(page).get_by_role("group", name="Mode").get_by_role("button", name=name)


def box(locator):
    b = locator.bounding_box()
    assert b, f"{locator} is not on the screen"
    return b


def bottom(b):
    return b["y"] + b["height"]


def test_a_phone_has_no_top_bar_but_a_strip_above_the_bottom_menu(open_at):
    page = open_at()
    strip(page).get_by_text("for you").wait_for()
    assert page.locator("header.top").count() == 0
    base = page.url.split("/#")[0]
    project = next(p for p in page.request.get(f"{base}/v1/overview").json()["projects"] if p["id"] == DEMO_ID)
    waiting = sum(project.get(f"waiting_{kind}") or 0 for kind in ("approvals", "questions", "proposals"))
    text = strip(page).inner_text()
    assert f"{project['agents_running']} running, {waiting} wait" in text and "Crowd control" in text
    tabs = box(page.get_by_role("navigation", name="Quick links"))
    stop = box(page.locator(".phone-strip .strip-stop"))
    whole = box(page.locator(".phone-strip"))
    assert bottom(whole) <= tabs["y"] + 1 and tabs["y"] - bottom(whole) <= 2
    assert stop["width"] >= 44 and stop["height"] >= 44 and box(strip(page))["height"] >= 44
    assert bottom(box(page.get_by_role("button", name="Add note"))) <= whole["y"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_project_name_is_the_title_of_each_of_its_pages(open_at):
    for where in ("", "/audit"):
        page = open_at(f"/p/{DEMO_ID}{where}")
        title = page.locator(".main").get_by_text("demo-shop", exact=True).first
        title.wait_for()
        assert box(title)["y"] < 80 and page.locator(".main .ptitle").count() == (1 if where else 0), where


def test_the_strip_opens_a_panel_with_everything_else(open_at):
    page = open_at()
    shown = opened(page)
    for name in ("Crowd control", "Let it rip"):
        option = mode(page, name)
        assert box(option)["height"] >= 44
    assert mode(page, "Crowd control").get_attribute("aria-pressed") == "true"
    assert "You approve plans and merges" in shown.inner_text()
    assert "The lead agent decides, you can step in" in shown.inner_text()
    for words in ("Phase", "Plan usage", "Project seats"):
        assert shown.get_by_text(words).first.is_visible()
    for name in ("Stage theme", "Jacket theme", "Kill the amps"):
        assert box(shown.get_by_role("button", name=name))["height"] >= 44
    tabs = box(page.get_by_role("navigation", name="Quick links"))
    assert bottom(box(shown)) <= tabs["y"] + 1
    assert not page.get_by_role("button", name="Add note").is_visible()


def test_the_seats_open_to_say_who_holds_each(open_at):
    page = open_at()
    seats = opened(page).locator("details")
    seats.get_by_text("of 4 set").click()
    for name in ("Label", "PO", "Tech lead", "Delivery"):
        seats.get_by_text(name, exact=True).wait_for()
    seats.get_by_text("seats: {label: {kind: human, name: Your name}}").wait_for()  # how to set the owner


def test_the_panel_takes_no_second_choice_while_the_first_is_saved(open_at):
    held = []
    page = open_at(before=lambda p: p.route(AUTONOMY, held.append))
    opened(page)
    mode(page, "Let it rip").click()
    until(lambda: held, "the change was sent", pump=pump(page))
    assert mode(page, "Let it rip").is_disabled() and mode(page, "Crowd control").is_disabled()
    held[0].continue_()
    strip(page).get_by_text("Let it rip").wait_for()


def test_a_reopened_panel_still_takes_no_second_choice(open_at):
    held = []
    page = open_at(before=lambda p: p.route(AUTONOMY, held.append))
    opened(page)
    mode(page, "Let it rip").click()
    until(lambda: held, "the change was sent", pump=pump(page))
    page.keyboard.press("Escape")
    panel(page).wait_for(state="detached")
    opened(page)
    assert mode(page, "Let it rip").is_disabled() and mode(page, "Crowd control").is_disabled()
    # the mode that is on cannot take the focus now: the panel takes it, it does not stay behind the dialog
    assert panel(page).evaluate("e => e === document.activeElement")
    held[0].continue_()
    strip(page).get_by_text("Let it rip").wait_for()


def test_a_change_being_saved_locks_only_its_own_project(open_at):
    held = []

    def twin(route):  # a second project: the demo's own answer under another id
        body = route.fetch(url=route.request.url.replace("/projects/twin", f"/projects/{DEMO_ID}")).json()
        route.fulfill(json=body | {"id": "twin"})

    def before(page):
        page.route("**/v1/projects/twin", twin)
        page.route(AUTONOMY, held.append)

    page = open_at(before=before)
    opened(page)
    mode(page, "Let it rip").click()
    until(lambda: held, "the change was sent", pump=pump(page))
    page.evaluate("location.hash = '#/p/twin'")
    panel(page).wait_for(state="detached")
    opened(page)
    assert mode(page, "Let it rip").is_enabled() and mode(page, "Crowd control").is_enabled()
    page.evaluate(f"location.hash = '#/p/{DEMO_ID}'")
    panel(page).wait_for(state="detached")
    opened(page)
    assert mode(page, "Let it rip").is_disabled()
    held[0].continue_()


def test_the_strip_says_what_runs_waits_and_the_mode_to_a_screen_reader(open_at):
    from playwright.sync_api import expect

    page = open_at()
    strip(page).get_by_text("for you").wait_for()
    for words in ("running", "for you", "Crowd control"):
        expect(strip(page)).to_have_accessible_description(re.compile(words))


@pytest.mark.parametrize("waiting, said", [(0, "running"), (1, "running, 1 waits for you"), (2, "running, 2 wait for you")])
def test_the_strip_counts_what_waits(open_at, waiting, said):
    def counted(route):
        body = route.fetch().json()
        for p in body["projects"]:
            p |= {"agents_running": 0, "waiting_approvals": waiting, "waiting_questions": 0, "waiting_proposals": 0}
        route.fulfill(json=body)

    page = open_at(before=lambda p: p.route("**/v1/overview", counted))
    strip(page).locator("b", has_text=re.compile(rf"^0 {said}$")).wait_for()


def test_widening_the_window_closes_the_drawer_and_lets_the_page_scroll(open_at):
    page = open_at()
    page.get_by_role("navigation", name="Quick links").get_by_role("button", name="More").click()
    page.locator("aside.side.open").wait_for()
    assert page.evaluate("document.body.style.overflow") == "hidden"
    page.set_viewport_size({"width": 1280, "height": 800})
    page.locator("header.top").wait_for()
    page.locator("aside.side.open").wait_for(state="detached")
    assert page.evaluate("document.body.style.overflow") == ""


def test_the_stop_waits_until_the_projects_are_known(browser, served):  # noqa: F811
    held, release = [], []
    page = browser.new_page(viewport=PHONE)
    try:
        page.route("**/v1/overview", lambda route: route.continue_() if release else held.append(route))
        page.goto(f"{served[0]}/#/p/{DEMO_ID}")
        stop = page.locator(".phone-strip .strip-stop")
        stop.wait_for()
        assert stop.is_disabled()
        until(lambda: held, "the overview was asked for", pump=pump(page))
        release.append(True)
        for route in held:
            route.continue_()
        page.locator(".phone-strip .strip-stop:enabled").wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("close", ["escape", "outside", "bottom menu", "more"])
def test_the_panel_closes(open_at, close):
    page = open_at()
    opened(page)
    if close == "escape":
        page.keyboard.press("Escape")
    elif close == "outside":
        page.mouse.click(195, 40)
    elif close == "more":
        page.get_by_role("navigation", name="Quick links").get_by_role("button", name="More").click()
    else:
        page.get_by_role("navigation", name="Quick links").get_by_role("link", name="Passes").click()
    panel(page).wait_for(state="detached")
    page.get_by_role("button", name="Add note").wait_for()
    assert strip(page).get_attribute("aria-expanded") == "false"
    if close == "escape":
        assert strip(page).evaluate("e => e === document.activeElement")


def test_the_mode_is_changed_in_the_panel(open_at):
    page = open_at()
    opened(page)
    mode(page, "Let it rip").click()
    strip(page).get_by_text("Let it rip").wait_for()
    panel(page).locator('[aria-pressed="true"]', has_text="Let it rip").wait_for()


def test_a_failed_mode_change_says_so(open_at):
    page = open_at(before=lambda p: p.route(AUTONOMY, lambda route: route.fulfill(
        status=500, json={"error": {"code": "BROKEN", "message": "the database is locked"}})))
    opened(page)
    mode(page, "Let it rip").click()
    said = page.get_by_role("status").get_by_text("Could not confirm the mode change: the database is locked")
    said.wait_for()
    assert mode(page, "Crowd control").get_attribute("aria-pressed") == "true"


@pytest.mark.parametrize("from_where", ["strip", "panel"])
def test_kill_the_amps_asks_first(open_at, from_where):
    sent = []
    page = open_at(before=lambda p: p.on("request", lambda r: r.method == "POST" and sent.append(r.url)))
    if from_where == "strip":
        page.locator(".phone-strip .strip-stop").click()
    else:
        opened(page).get_by_role("button", name="Kill the amps").click()
    ask = page.get_by_role("dialog", name="Kill the amps?")
    ask.wait_for()
    assert not sent
    ask.get_by_role("button", name="Cancel").click()
    ask.wait_for(state="detached")
    assert not sent
    if from_where == "panel":
        assert strip(page).evaluate("e => e === document.activeElement")  # the panel is gone: focus is on its strip
    page.locator(".phone-strip .strip-stop").click()
    page.get_by_role("button", name="Stop all runs").click()
    page.get_by_role("status").get_by_text("Amps off.").wait_for()


def test_the_theme_is_changed_in_the_panel(open_at):
    page = open_at()
    opened(page).get_by_role("button", name="Jacket theme").click()
    assert page.locator("html").get_attribute("data-theme") == "jacket"


def test_the_panel_shows_why_a_usage_reading_is_stale(open_at):
    reading = {"seat": "default", "five_hour": {"utilization": 0.42, "resets_at": "2030-01-07T16:00:00Z"},
               "seven_day": 0.18, "age_s": 4000, "stale": True,
               "poll_error": "no answer"}
    page = open_at(before=lambda p: p.route("**/v1/usage/meter", lambda route: route.fulfill(
        json={"seats": [reading]})))
    shown = opened(page)
    shown.get_by_text("Reading is stale (no answer). Nothing new starts until it is fresh.").first.wait_for()
    assert "resets" in shown.inner_text().lower() and "42%" in shown.inner_text()


def test_a_sandbox_warning_stays_on_the_page(open_at):
    def warned(route):
        warning = {"ok": False, "missing": ["socat"], "message": "The sandbox cannot start: socat is missing."}
        route.fulfill(json=route.fetch().json() | {"sandbox": warning})

    page = open_at(before=lambda p: p.route("**/v1/overview", warned))
    warning = page.get_by_role("alert").filter(has_text="socat is missing")
    warning.wait_for()
    assert bottom(box(warning)) <= box(page.locator(".phone-strip"))["y"]


def test_the_box_for_writing_stands_above_the_strip(open_at):
    page = open_at(f"/p/{DEMO_ID}/chat")
    send = page.locator("main.content .compose")
    send.wait_for()
    assert bottom(box(send)) <= box(page.locator(".phone-strip"))["y"] + 1


def test_a_page_of_no_project_has_the_counts_and_the_stop_without_a_mode(open_at):
    page = open_at("/")
    strip(page).get_by_text("running").wait_for()
    assert "Crowd control" not in strip(page).inner_text()
    shown = opened(page)
    assert shown.get_by_role("group", name="Mode").count() == 0
    assert shown.get_by_role("button", name="Kill the amps").is_visible()


@pytest.mark.parametrize("theme", ["neon", "jacket"])
def test_nothing_of_the_page_shows_through_the_strip_or_the_panel(open_at, theme):
    page = open_at(before=lambda p: p.add_init_script(f"localStorage.setItem('bs-theme', '{theme}')"))
    assert page.locator("html").get_attribute("data-theme") == theme
    opaque = "e => getComputedStyle(e).backgroundColor.startsWith('rgb(')"  # rgba() is see-through
    assert page.locator(".phone-strip").evaluate(opaque)
    assert opened(page).evaluate(opaque)


@pytest.mark.parametrize("now, name", [("supervised", "Crowd control"), ("autonomous", "Let it rip")])
def test_the_panel_opens_on_the_mode_that_is_on(open_at, served, now, name):  # noqa: F811
    sent = []
    page = open_at()
    assert page.request.put(f"{served[0]}/v1/projects/{DEMO_ID}/autonomy", data={"autonomy": now}).ok
    page.reload()
    strip(page).get_by_text(name).wait_for()
    page.on("request", lambda r: r.method == "PUT" and sent.append(r.post_data_json["autonomy"]))
    opened(page)
    assert mode(page, name).evaluate("e => e === document.activeElement")
    page.keyboard.press("Enter")  # picks what is already on
    until(lambda: sent, "the choice was sent", pump=pump(page))
    assert sent == [now]


@pytest.mark.parametrize("field, value, said", [
    ("seat_owner", {"id": "u1", "name": "Robin Vale"}, "Robin Vale"),
    ("seat_waiting", "Robin Vale has not accepted the seat", "not accepted yet"),
])
def test_the_panel_says_whose_claude_seat_the_project_uses(open_at, field, value, said):
    page = open_at(before=lambda p: p.route(f"**/v1/projects/{DEMO_ID}", lambda route: route.fulfill(
        json=route.fetch().json() | {field: value})))
    row = opened(page).locator(".panel-row").filter(has_text="Claude seat")
    row.get_by_text(said, exact=True).wait_for()


def test_the_kill_in_the_panel_waits_until_the_projects_are_known(open_at):
    held = []
    page = open_at(before=lambda p: p.route("**/v1/overview", held.append))
    assert opened(page).get_by_role("button", name="Kill the amps").is_disabled()
    until(lambda: held, "the overview was asked for", pump=pump(page))


@pytest.mark.parametrize("where, item", [("", "Home"), ("/chat", "Chat"), ("/approvals", "Passes"), ("/inbox", "Inbox")])
def test_the_bottom_menu_link_of_the_page_you_are_on_closes_the_panel(open_at, where, item):
    page = open_at(f"/p/{DEMO_ID}{where}")
    opened(page)
    page.get_by_role("navigation", name="Quick links").get_by_role("link", name=item).click()
    panel(page).wait_for(state="detached")


def test_the_strip_and_the_panel_look_like_the_drawing(open_at):
    page = open_at()
    look = """(e, names) => Object.fromEntries(names.map((n) => [n, getComputedStyle(e)[n]]))"""
    probe = """(v) => { const e = document.body.appendChild(document.createElement('i'))
        e.style.color = `var(${v})`; const c = getComputedStyle(e).color; e.remove(); return c }"""
    hi, seam, gold = (page.evaluate(probe, v) for v in ("--panel-hi", "--seam", "--gold"))
    whole = page.locator(".phone-strip")
    assert box(whole)["height"] == 58
    assert whole.evaluate(look, ["backgroundColor", "borderTopColor"]) == {"backgroundColor": hi, "borderTopColor": seam}
    shown = opened(page)
    assert shown.evaluate(look, ["borderTopLeftRadius"]) == {"borderTopLeftRadius": "16px"}
    on, off = mode(page, "Crowd control"), mode(page, "Let it rip")
    card = ["backgroundColor", "borderTopColor", "borderTopWidth"]
    assert on.evaluate(look, card) == {"backgroundColor": "rgba(0, 0, 0, 0)", "borderTopColor": gold, "borderTopWidth": "2px"}
    assert off.evaluate(look, card) == {"backgroundColor": "rgba(0, 0, 0, 0)", "borderTopColor": seam, "borderTopWidth": "2px"}
    assert on.locator("b").evaluate(look, ["textTransform"]) == {"textTransform": "none"}
    value = shown.locator(".panel-row").filter(has_text="Project seats").locator("span").last
    assert value.evaluate(look, ["fontWeight", "textTransform"]) == {"fontWeight": "700", "textTransform": "uppercase"}


def test_the_light_theme_tells_the_mode_that_is_on_from_the_other(open_at):
    page = open_at(before=lambda p: p.add_init_script("localStorage.setItem('bs-theme', 'jacket')"))
    opened(page)
    edge = "e => getComputedStyle(e).borderTopColor"
    assert mode(page, "Crowd control").evaluate(edge).startswith("rgb(")  # solid gold
    assert mode(page, "Let it rip").evaluate(edge).startswith("rgba(")  # its stitch is gold too: faint


def test_a_wide_screen_keeps_the_top_bar(open_at):
    page = open_at(size={"width": 1280, "height": 800})
    page.locator("header.top .mode-chip").wait_for()
    assert page.locator("header.top .btn-kill").is_visible()
    assert page.locator(".phone-strip").count() == 0


def test_narrowing_the_window_swaps_the_bar_for_the_strip_and_back(open_at):
    page = open_at(size={"width": 1280, "height": 800})
    page.locator("header.top .mode-chip").wait_for()
    page.set_viewport_size(PHONE)
    strip(page).wait_for()
    page.locator("header.top").wait_for(state="detached")
    page.set_viewport_size({"width": 1280, "height": 800})
    page.locator("header.top .mode-chip").wait_for()
    page.wait_for_function("""() => getComputedStyle(document.documentElement).getPropertyValue('--top-h')
        === document.querySelector('header.top').offsetHeight + 'px'""")
