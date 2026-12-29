"""The mode in a project's top bar opens a menu with both modes; choosing one changes it there, on a narrow and a wide
desktop window, and the Gates page shows the same. A phone has no top bar: test_ui_phone_strip.py.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from tests.test_ui_next_actor import app_url, browser  # noqa: F401  (fixtures)
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page, pump
from tests.waiting import until

SIZES = {"narrow": {"width": 1041, "height": 800}, "desktop": {"width": 1280, "height": 800}}
AUTONOMY = f"**/v1/projects/{DEMO_ID}/autonomy"
CHIP = "header.top .mode-chip"


def option(page, name):
    return page.get_by_role("group", name="Mode").get_by_role("button", name=name)


def gates_option(page, name):
    return page.get_by_role("group", name="Autonomy").get_by_role("button", name=name)


def pressed(button):
    return button.get_attribute("aria-pressed")


@pytest.fixture(params=SIZES)
def page(request, browser, app_url):  # noqa: F811
    page = browser.new_page(viewport=SIZES[request.param])
    try:
        page.goto(f"{app_url[0]}/#/p/{DEMO_ID}")
        page.locator(CHIP).wait_for()
        yield page
    finally:
        close_page(page)


def test_the_menu_shows_both_modes_and_marks_the_current_one(page):
    chip = page.locator(CHIP)
    assert chip.inner_text().strip().lower() == "crowd control"
    assert chip.get_attribute("aria-expanded") == "false"
    chip.click()
    assert chip.get_attribute("aria-expanded") == "true"
    assert pressed(option(page, "Crowd control")) == "true" and pressed(option(page, "Let it rip")) == "false"
    assert "You decide every gate" in option(page, "Crowd control").inner_text()
    assert ("The lead agent decides most gates for you. Task branches are pushed once push is set up."
            in option(page, "Let it rip").inner_text())
    assert option(page, "Crowd control").evaluate("e => e === document.activeElement")
    menu, width = page.get_by_role("group", name="Mode").bounding_box(), page.viewport_size["width"]
    assert menu["x"] >= 0 and menu["x"] + menu["width"] <= width
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_top_bar_changes_the_mode_both_ways_and_gates_shows_it(page, app_url):  # noqa: F811
    chip = page.locator(CHIP)
    chip.click()
    option(page, "Let it rip").click()
    page.locator(CHIP, has_text="Let it rip").wait_for()
    page.get_by_role("group", name="Mode").wait_for(state="detached")
    assert chip.evaluate("e => e === document.activeElement")

    page.goto(f"{app_url[0]}/#/p/{DEMO_ID}/gates")
    page.get_by_role("group", name="Autonomy").wait_for()
    assert pressed(gates_option(page, "Let it rip")) == "true"

    chip.click()
    assert pressed(option(page, "Let it rip")) == "true"
    option(page, "Crowd control").click()
    page.locator(CHIP, has_text="Crowd control").wait_for()
    page.get_by_role("group", name="Autonomy").locator("[aria-pressed=true]", has_text="Crowd control").wait_for()


def test_the_gates_switch_changes_the_top_bar(page, app_url):  # noqa: F811
    page.goto(f"{app_url[0]}/#/p/{DEMO_ID}/gates")
    gates_option(page, "Let it rip").click()
    page.locator(CHIP, has_text="Let it rip").wait_for()


def test_a_failed_change_says_so_and_keeps_the_old_mode(page):
    page.route(AUTONOMY, lambda route: route.fulfill(
        status=500, json={"error": {"code": "BROKEN", "message": "the database is locked"}}))
    page.locator(CHIP).click()
    option(page, "Let it rip").click()
    page.get_by_role("status").get_by_text("Could not confirm the mode change: the database is locked").wait_for()
    # solid: the page under it must not print through the message
    colour = page.locator(".toast .errbox").evaluate("e => getComputedStyle(e).backgroundColor")
    assert colour.startswith("rgb("), colour
    page.get_by_role("group", name="Mode").wait_for(state="detached")
    chip = page.locator(CHIP)
    assert chip.inner_text().strip().lower() == "crowd control"
    chip.click()
    assert pressed(option(page, "Crowd control")) == "true" and option(page, "Let it rip").is_enabled()


def test_the_menu_takes_no_second_choice_while_the_first_is_saved(page):
    held = []
    page.route(AUTONOMY, held.append)
    page.locator(CHIP).click()
    option(page, "Let it rip").click()
    until(lambda: held, "the change was sent", pump=pump(page))
    assert option(page, "Let it rip").is_disabled() and option(page, "Crowd control").is_disabled()
    assert page.locator(CHIP).inner_text().strip().lower() == "crowd control"
    held[0].continue_()
    page.locator(CHIP, has_text="Let it rip").wait_for()


def test_the_current_mode_closes_the_menu_and_changes_nothing(page):
    page.locator(CHIP).click()
    option(page, "Crowd control").click()
    page.get_by_role("group", name="Mode").wait_for(state="detached")
    chip = page.locator(CHIP)
    assert chip.inner_text().strip().lower() == "crowd control" and chip.evaluate("e => e === document.activeElement")


def without_live_events(page):
    """Only the page's own reload after a change can update it."""
    page.route("**/v1/projects/*/events*", lambda route: route.abort())
    page.reload()
    page.locator(CHIP).wait_for()


def test_a_lost_answer_is_not_called_unchanged_and_the_mode_is_read_again(page):
    without_live_events(page)

    def applied_then_lost(route):
        route.fetch()
        route.abort()

    page.route(AUTONOMY, applied_then_lost)
    page.locator(CHIP).click()
    option(page, "Let it rip").click()
    page.get_by_role("status").get_by_text("Could not confirm the mode change").wait_for()
    page.locator(CHIP, has_text="Let it rip").wait_for()


def test_the_mode_still_shown_can_be_picked_before_the_new_one_is_read(page):
    without_live_events(page)
    held, sent = [], []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.on("request", lambda r: r.method == "PUT" and sent.append(r.post_data_json["autonomy"]))
    chip = page.locator(CHIP)
    chip.click()
    option(page, "Let it rip").click()
    until(lambda: held, "the project is being read again", pump=pump(page))
    page.get_by_role("group", name="Mode").wait_for(state="detached")
    chip.click()
    option(page, "Crowd control").click()
    until(lambda: len(sent) == 2, "the second choice was sent", pump=pump(page), observe=lambda: sent)
    assert sent == ["autonomous", "supervised"]


def test_the_open_menu_stays_under_its_chip_when_the_bar_grows(page):
    chip = page.locator(CHIP)
    chip.click()
    page.get_by_role("group", name="Mode").wait_for()
    before = chip.bounding_box()["y"]
    # what a late reading or a late font does: something above the chip grows after the menu is open
    page.locator("header.top .ttl").evaluate("e => e.style.paddingBottom = '60px'")
    assert chip.bounding_box()["y"] > before
    page.wait_for_function("""() => {
        const chip = document.querySelector('header.top .mode-chip').getBoundingClientRect()
        const menu = document.querySelector('.mode-menu').getBoundingClientRect()
        return Math.abs(menu.top - chip.bottom - 6) <= 1
    }""")
    chip.click()
    page.get_by_role("group", name="Mode").wait_for(state="detached")


@pytest.mark.parametrize("close",["escape", "outside", "chip", "another page"])
def test_the_menu_closes_without_a_change(page, app_url, close):  # noqa: F811
    chip = page.locator(CHIP)
    chip.click()
    menu = page.get_by_role("group", name="Mode")
    menu.wait_for()
    if close == "escape":
        page.keyboard.press("Escape")
    elif close == "outside":
        page.locator("header.top .ttl").click()
    elif close == "chip":
        chip.click()
    else:
        page.goto(f"{app_url[0]}/#/p/{DEMO_ID}/audit")
    menu.wait_for(state="detached")
    assert chip.get_attribute("aria-expanded") == "false"
    assert chip.inner_text().strip().lower() == "crowd control"
    if close == "escape":
        assert chip.evaluate("e => e === document.activeElement")


def test_only_escape_closes_the_menu_from_the_keyboard(page):
    page.locator(CHIP).click()
    page.get_by_role("group", name="Mode").wait_for()
    page.keyboard.press("Tab")
    assert option(page, "Let it rip").evaluate("e => e === document.activeElement")


@pytest.mark.parametrize("before", ["never opened", "closed again"])
def test_escape_with_the_menu_closed_leaves_the_focus_alone(page, before):
    if before == "closed again":
        page.locator(CHIP).click()
        page.get_by_role("group", name="Mode").wait_for()
        page.locator("header.top .ttl").click()
        page.get_by_role("group", name="Mode").wait_for(state="detached")
    theme = page.get_by_role("button", name="Stage theme")
    theme.focus()
    page.keyboard.press("Escape")
    assert theme.evaluate("e => e === document.activeElement")


def test_the_open_menu_follows_its_chip_sideways(page):
    chip = page.locator(CHIP)
    chip.click()
    page.get_by_role("group", name="Mode").wait_for()
    before = chip.bounding_box()["x"]
    chip.evaluate("e => e.style.marginLeft = '40px'")
    assert chip.bounding_box()["x"] != before
    page.wait_for_function("""() => {
        const chip = document.querySelector('header.top .mode-chip').getBoundingClientRect()
        const bar = document.querySelector('header.top').getBoundingClientRect()
        const menu = document.querySelector('.mode-menu').getBoundingClientRect()
        return Math.abs(menu.left - Math.min(chip.left, bar.right - menu.width - 14)) <= 1
    }""")


# every waiting frame runs in the first turn after the chip leaves the page: what a busy machine does now and then
FRAME_AT_ONCE = """(() => {
    const waiting = new Map()
    let last = 0
    const run = (id) => { const f = waiting.get(id); waiting.delete(id); if (f) f(performance.now()) }
    const real = window.requestAnimationFrame.bind(window)
    window.requestAnimationFrame = (f) => { const id = ++last; waiting.set(id, f); real(() => run(id)); return id }
    window.cancelAnimationFrame = (id) => { waiting.delete(id) }
    let shown = false
    new MutationObserver(() => {
        const there = !!document.querySelector('.mode-chip')
        if (shown && !there) [...waiting.keys()].forEach(run)
        shown = there
    }).observe(document, { childList: true, subtree: true })
})()"""


def test_leaving_the_project_with_the_menu_open_raises_nothing(page, app_url):  # noqa: F811
    errors = []
    page.on("pageerror", errors.append)
    page.add_init_script(FRAME_AT_ONCE)
    page.reload()
    page.locator(CHIP).click()
    page.get_by_role("group", name="Mode").wait_for()
    page.goto(f"{app_url[0]}/#/")
    page.locator(CHIP).wait_for(state="detached")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    assert errors == []


def test_a_closed_menu_asks_for_no_more_frames(page):
    page.evaluate("""() => {
        window.realFrame = window.requestAnimationFrame.bind(window)
        window.frames_asked = 0
        window.requestAnimationFrame = (f) => { window.frames_asked++; return window.realFrame(f) }
    }""")
    page.locator(CHIP).click()
    page.wait_for_function("window.frames_asked > 2")
    page.keyboard.press("Escape")
    page.get_by_role("group", name="Mode").wait_for(state="detached")
    two_frames = "() => new Promise(r => window.realFrame(() => window.realFrame(r)))"
    page.evaluate(two_frames)
    before = page.evaluate("window.frames_asked")
    page.evaluate(two_frames)
    assert page.evaluate("window.frames_asked") == before
