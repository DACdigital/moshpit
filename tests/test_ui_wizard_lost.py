"""The new-project wizard when the answer to "Create and start Discovery" never comes, at phone and desktop widths:
the button stops spinning and says the answer did not come, the project opens once it exists for the same folder,
and an "already exists" message links to that project. The auto-open ends when the person edits the form or leaves
the wizard, and a lookup that answers after the edit brings no alert or link back; the looking itself is bounded
(a hung lookup is abandoned, the ticks do not pile them up) and matches on the server's terms (the id its name
makes and the real path of the folder, not only the typed text).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import httpx
import pytest

from moshpit.api import create_app
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

NAME = "Invoice reconciler"
SLUG = "invoice-reconciler"
LOST = "The answer did not come"

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


@pytest.fixture
def app(tmp_path):
    """A served app with an empty database. The repo folder is a sibling of the database folder: the database's
    folder is denied for new projects, and the sibling survives the autouse cleanup of `tmp_path`'s neighbours."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    repo = str((tmp_path.parent / f"{tmp_path.name}-invoice-repo").resolve())
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, repo, tmp_path


def fill_wizard(page, repo, message="A reconciler for invoices."):
    page.locator("#w-name").fill(NAME)
    page.locator("#w-repo").fill(repo)
    page.get_by_role("button", name="Next", exact=True).click()
    page.get_by_role("button", name="Next", exact=True).click()
    page.locator("#w-msg").fill(message)


def create_button(page):
    return page.get_by_role("button", name="Create and start Discovery")


def make_project(base, repo):
    """Create the project behind the browser's back, the way a request that already landed would have."""
    r = httpx.post(f"{base}/v1/projects", json={"name": NAME, "repo_path": repo, "create_repo": True,
                                                "project_type": ["generic"]}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_dropped_connection_says_the_answer_did_not_come(browser, app, size):
    """The create request goes out and the connection drops: the button must stop saying "Creating" and say what
    happened instead of spinning forever."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)  # never fulfilled: the answer does not come
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        assert held, "the create request never reached the route"
        page.context.set_offline(True)  # the connection drops while the request waits
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-lost-{size}.png"))
        # the button is usable again: it says what it will do, not that it is still waiting
        create_button(page).wait_for()
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_when_the_connection_comes_back_it_opens_the_project_of_the_same_folder(browser, app, size):
    """After the lost answer, the project may well exist (the request landed before the drop). Once the connection
    is back the wizard finds it for the same folder and opens it, without the person pressing anything."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()

    def hold(route):
        if route.request.method == "POST":
            pass  # held: the answer does not come
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        make_project(base, repo)  # the request had landed: the project exists
        page.context.set_offline(False)
        until(lambda: f"/p/{SLUG}/discovery" in page.url, "the project opened after the reconnect",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl", has_text=NAME).wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-reopened-{size}.png"))
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_already_exists_links_to_that_project(browser, app, size):
    """The project exists for the folder (an earlier press landed): the "already exists" message offers a way on —
    a link that opens that project."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="already exists").wait_for()
        link = page.get_by_role("link", name="Open the project")
        link.wait_for()
        link.scroll_into_view_if_needed()  # the message and the link are below the fold on a phone
        page.screenshot(path=str(tmp_path / f"wizard-exists-link-{size}.png"))
        link.click()
        until(lambda: page.url.endswith(f"/p/{SLUG}"), "the project opened from the link",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl", has_text=NAME).wait_for()
    finally:
        close_page(page)
        ctx.close()


def make_other_project(base, repo):
    """Create a project of another name for another folder behind the browser's back."""
    r = httpx.post(f"{base}/v1/projects", json={"name": "Other thing", "repo_path": repo, "create_repo": True,
                                                "project_type": ["generic"]}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()


def settle_count(lst, page, stable=50):
    """Wait until the length of `lst` stops growing: fake-clock timers fire far faster than Playwright dispatches
    route handlers in real time, so a count read right after them is too low."""
    last, same = -1, 0
    while same < stable:
        n = len(lst)
        same = same + 1 if n == last else 0
        last = n
        pump(page)()
    return last


EDIT_ROWS = ["name-and-folder", "message", "step", "type", "limits"]


def apply_edit(page, edit):
    """Change one part of the filled-in wizard form, without pressing anything that submits."""
    if edit == "name-and-folder":  # back to the first step and change the name and the folder
        page.get_by_role("button", name="Back", exact=True).click()
        page.get_by_role("button", name="Back", exact=True).click()
        page.locator("#w-name").fill("Something else")
        page.locator("#w-repo").fill("elsewhere")
    elif edit == "message":
        page.locator("#w-msg").fill("A different first message")
    elif edit == "step":  # move to another step and change nothing else
        page.get_by_role("button", name="Back", exact=True).click()
    elif edit == "type":  # back to the second step and pick another project type (the server's list, not the fallback)
        page.get_by_role("button", name="Back", exact=True).click()
        page.locator(".types .opt", has_text="AI or machine learning").click()
    else:  # "limits": back to the second step and change the agent limit
        page.get_by_role("button", name="Back", exact=True).click()
        page.locator("#w-agents").fill("3")


@pytest.mark.parametrize("edit", EDIT_ROWS)
def test_an_edit_of_the_form_ends_the_auto_open(browser, app, edit):
    """The answer was lost and the person edits the form — a field or the step: the auto-open is over. When the
    connection comes back the wizard must stay where the person is, with the message retracted, instead of opening
    the project of the form that was just edited away."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)  # never fulfilled: the answer does not come
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)  # the connection drops while the request waits
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        apply_edit(page, edit)
        page.get_by_role("alert").filter(has_text=LOST).wait_for(state="detached", timeout=5000)
        page.context.set_offline(False)  # the connection comes back: the auto-open must not start again
        with pytest.raises(AssertionError):
            until(lambda: "/p/" in page.url, "the wizard opened the edited-away project", wait_s=2,
                  observe=lambda: page.url, pump=pump(page))
        assert page.url.endswith("/#/new"), page.url
        page.screenshot(path=str(tmp_path / f"wizard-edited-{edit}.png"))
    finally:
        close_page(page)
        ctx.close()


def test_an_edit_while_the_lookup_is_under_way_ends_it(browser, app):
    """The connection comes back and the wizard looks — and the person types a new first message while the lookup
    is under way: when the lookup answers, the wizard must not pull them to the project. The typed text stays."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get, responses = [], [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_get.append(route)  # the lookup waits: the person edits while it is under way

    page.on("response", lambda r: responses.append(r.url))
    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        page.context.set_offline(False)  # the connection is back: the wizard looks
        until(lambda: held_get, "the lookup never started", observe=lambda: len(held_get), pump=pump(page))
        page.locator("#w-msg").fill("A different first message")
        page.get_by_role("alert").filter(has_text=LOST).wait_for(state="detached", timeout=5000)
        for route in held_get:
            route.continue_()
        until(lambda: any(u.endswith("/v1/projects") for u in responses), "the lookup never answered",
              observe=lambda: responses, pump=pump(page))
        pump(page)()
        assert "/p/" not in page.url, page.url
        assert page.locator("#w-msg").input_value() == "A different first message"
        page.screenshot(path=str(tmp_path / "wizard-edited-mid-lookup.png"))
    finally:
        close_page(page)
        ctx.close()


def test_the_wait_runs_out_while_online(browser, app):
    """The request goes out and the network stays up while no answer comes: the wait runs out on its own and the
    button says the answer did not come — it does not spin forever just because the connection never dropped."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    page.clock.install()  # the 60 s wait is page time: jump over it instead of waiting for it
    held = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)  # never fulfilled: no answer comes while the network is up
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        assert held, "the create request never reached the route"
        page.clock.fast_forward(59_000)  # just before the wait runs out: the button still waits
        assert page.get_by_role("alert").count() == 0, "the message came before the wait ran out"
        assert page.get_by_role("button", name="Creating").count() == 1
        page.clock.fast_forward(2_000)  # past the wait: the request is abandoned and the answer is called lost
        page.get_by_role("alert").filter(has_text=LOST).wait_for(timeout=5000)
        create_button(page).wait_for(timeout=5000)  # the button is usable again
        page.screenshot(path=str(tmp_path / "wizard-wait-ran-out.png"))
    finally:
        close_page(page)
        ctx.close()


def test_leaving_the_wizard_ends_the_looking(browser, app):
    """The person leaves the wizard while a lookup is under way (without touching a field): when the lookup
    answers, the wizard must not pull them to the project — the leaving ended the looking. Nothing keeps looking
    afterwards either: no tick, no 'online'-triggered look."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    page.clock.install()  # the 60 s wait is page time: jump over it instead of waiting for it
    held_post, held_look, responses = [], [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_look.append(route)  # the lookup waits: the person leaves while it is under way

    page.on("response", lambda r: responses.append(r.url))
    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.clock.fast_forward(61_000)  # the wait runs out: the answer is called lost, the wizard starts looking
        until(lambda: held_look, "the looking never started", observe=lambda: len(held_look), pump=pump(page))
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        page.evaluate("location.hash = '#/'")  # the person leaves: a hash change, without a reload
        for route in held_look:
            route.continue_()
        until(lambda: any(u.endswith("/v1/projects") for u in responses), "the lookup never answered",
              observe=lambda: responses, pump=pump(page))
        settle_count(held_look, page)
        assert page.url.endswith("/#/"), page.url
        assert "/p/" not in page.url, page.url
        before = len(held_look)
        page.clock.run_for(5_000)  # a tick period passes
        settle_count(held_look, page)
        page.context.set_offline(True)  # and the connection drops and comes back: 'online' fires
        page.context.set_offline(False)
        settle_count(held_look, page)
        assert len(held_look) == before, f"the wizard kept looking after leaving ({len(held_look)} looks)"
    finally:
        close_page(page)
        ctx.close()


def test_a_project_on_another_folder_is_not_opened(browser, app):
    """The answer was lost for one folder and a different project exists for another folder: the looking is for
    the folder of the press — the other project must not be opened just because it is there."""
    base, repo, tmp_path = app
    other = str((tmp_path.parent / f"{tmp_path.name}-other-repo").resolve())
    make_other_project(base, other)  # a project of another name for another folder
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held = []
    responses = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()  # the lookup answers: it finds only the other project

    page.on("response", lambda r: responses.append(r.url))
    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        page.context.set_offline(False)  # the connection is back: the wizard looks
        until(lambda: any(u.endswith("/v1/projects") for u in responses), "the lookup never answered",
              observe=lambda: responses, pump=pump(page))
        pump(page)()
        assert page.url.endswith("/#/new"), page.url
        page.get_by_role("alert").filter(has_text=LOST).wait_for()  # the message stays
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_typed_folder_that_is_a_link_opens_the_project_of_its_target(browser, app, tmp_path, size):
    """The person types a folder that is a symlink: the server keeps the real path of the target, so comparing the
    typed text with the stored path never matches. The looking finds the project by the id its name makes."""
    base, _, _ = app
    target = str((tmp_path.parent / f"{tmp_path.name}-target-repo").resolve())
    link = tmp_path.parent / f"{tmp_path.name}-link-repo"
    link.symlink_to(target)
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, str(link))
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        make_project(base, str(link))  # the request had landed: the server stored the target's real path
        page.context.set_offline(False)
        until(lambda: f"/p/{SLUG}" in page.url, "the project of the typed link never opened", wait_s=10,
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl", has_text=NAME).wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-link-opened-{size}.png"))
    finally:
        close_page(page)
        ctx.close()


def test_already_exists_says_the_message_before_the_lookup_answers(browser, app):
    """The project already exists: the message must be shown at once — the lookup of the project to link to is a
    second request that must not hold the answer of the press. The link appears when the lookup answers."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_get = []

    def hold(route):
        if route.request.method == "GET":
            held_get.append(route)  # the lookup of the project to link to waits
        else:
            route.continue_()  # the press reaches the server: it answers 409 already exists

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="already exists").wait_for(timeout=5000)
        create_button(page).wait_for(timeout=5000)  # the button is usable while the lookup is still under way
        assert page.get_by_role("link", name="Open the project").count() == 0, "the link came before its lookup"
        for route in held_get:
            route.continue_()
        page.get_by_role("link", name="Open the project").wait_for(timeout=5000)
        page.screenshot(path=str(tmp_path / "wizard-exists-message-first.png"))
    finally:
        close_page(page)
        ctx.close()


def test_an_edit_after_the_exists_message_stops_the_coming_link(browser, app):
    """The project already exists and the message is shown, but the lookup of the link is still under way and the
    person edits the form: the message ends (the same rule as for a lost answer), and when the lookup answers it
    must not bring an alert or a link back. The typed text stays."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_get = []
    hold_lookup = False  # only the lookup of the link is held: the page's own refresh answers at once

    def hold(route):
        if route.request.method == "GET" and hold_lookup:
            held_get.append(route)  # the lookup of the project to link to waits
        else:
            route.continue_()  # the press reaches the server: it answers 409 already exists

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        hold_lookup = True  # from the press on, a GET of the project list is the lookup of the link
        create_button(page).click()
        alert = page.get_by_role("alert").filter(has_text="already exists")
        alert.wait_for(timeout=5000)
        page.locator("#w-msg").fill("A different first message")  # the person edits: the message ends
        alert.wait_for(state="detached", timeout=5000)
        assert len(held_get) == 1, f"the lookup was not held: {len(held_get)} requests"
        with page.expect_response(lambda r: r.url.endswith("/v1/projects"), timeout=5000):
            for route in held_get:
                route.continue_()
        # the answered lookup must bring nothing back: no alert and no link — a bounded window, as above for a
        # navigation that must not come; it is longer than the lookup needs to land
        with pytest.raises(AssertionError):
            until(lambda: page.get_by_role("alert").count() > 0
                  or page.get_by_role("link", name="Open the project").count() > 0,
                  "the answered lookup brought an alert or a link back after the edit", wait_s=5,
                  observe=lambda: page.get_by_role("alert").count(), pump=pump(page))
        assert page.locator("#w-msg").input_value() == "A different first message"
        page.screenshot(path=str(tmp_path / "wizard-exists-edited-link-stopped.png"))
    finally:
        close_page(page)
        ctx.close()


def test_the_link_comes_only_when_the_lookup_finds_the_project(browser, app):
    """The project already exists, the message is shown and the lookup of the link is held; the lookup then answers
    with a list that does not hold the project (it went away in the meantime, or the name does not give that id on
    the server's terms): no link comes, and the message stays."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_get = []
    hold_lookup = False  # only the lookup of the link is held: the page's own refresh answers at once

    def hold(route):
        if route.request.method == "GET" and hold_lookup:
            held_get.append(route)  # the lookup of the project to link to waits
        else:
            route.continue_()  # the press reaches the server: it answers 409 already exists

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        hold_lookup = True  # from the press on, a GET of the project list is the lookup of the link
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="already exists").wait_for(timeout=5000)
        assert len(held_get) == 1, f"the lookup was not held: {len(held_get)} requests"
        # the lookup answers with a list without the project: the link must not come, the message must stay
        with page.expect_response(lambda r: r.url.endswith("/v1/projects"), timeout=5000):
            held_get[0].fulfill(status=200, content_type="application/json", body='{"items": []}')
        with pytest.raises(AssertionError):
            until(lambda: page.get_by_role("link", name="Open the project").count() > 0,
                  "the lookup brought a link for a project it did not find", wait_s=5,
                  observe=lambda: page.get_by_role("link", name="Open the project").count(), pump=pump(page))
        assert page.get_by_role("alert").filter(has_text="already exists").count() == 1
        page.screenshot(path=str(tmp_path / "wizard-exists-lookup-found-nothing.png"))
    finally:
        close_page(page)
        ctx.close()


def test_a_late_success_after_leaving_does_not_navigate(browser, app):
    """The person leaves the wizard and the create request answers 201 afterwards: the wizard is gone — the late
    success must not pull the person back to the project page."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held, responses = [], []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()

    page.on("response", lambda r: responses.append(r.url))
    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        assert held, "the create request never reached the route"
        page.evaluate("location.hash = '#/'")  # the person leaves before the answer comes
        held[0].fulfill(status=201, content_type="application/json", body=f'{{"id": "{SLUG}"}}')
        until(lambda: any(u.endswith("/v1/projects") for u in responses), "the late answer never came",
              observe=lambda: responses, pump=pump(page))
        pump(page)()
        assert page.url.endswith("/#/"), page.url
        assert "/p/" not in page.url, page.url
    finally:
        close_page(page)
        ctx.close()


def test_pressing_create_while_offline_says_nothing_was_created(browser, app):
    """The device is offline when Create is pressed: no request can go out — the wizard must say that the request
    did not go through, not that the project may have been created anyway."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        page.context.set_offline(True)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="offline").wait_for(timeout=5000)
        create_button(page).wait_for(timeout=5000)  # the button is usable again
        page.screenshot(path=str(tmp_path / "wizard-offline-press.png"))
    finally:
        close_page(page)
        ctx.close()


def test_the_looking_is_bounded_and_does_not_pile_up(browser, app):
    """A lookup that never answers is abandoned after a bounded wait and the next tick tries again; while a lookup
    is under way the ticks must not pile up new ones. On a half-dead connection the wizard issues a few looks, not
    one every five seconds forever."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    page.clock.install()  # the 60 s wait and the 5 s ticks are page time: jump over them
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_get.append(route)  # never answered: a half-dead connection

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.clock.fast_forward(61_000)  # the wait runs out: the answer is called lost, the wizard starts looking
        until(lambda: held_get, "the looking never started", observe=lambda: len(held_get), pump=pump(page))
        page.clock.run_for(25_000)  # five ticks pass over a lookup that never answers (run_for fires every repetition)
        last = settle_count(held_get, page)
        # a retry happened (the hung lookup was abandoned) but the ticks did not pile looks up (a few, not six)
        assert 2 <= last <= 3, f"the looking issued {last} requests over 25 s"
    finally:
        close_page(page)
        ctx.close()