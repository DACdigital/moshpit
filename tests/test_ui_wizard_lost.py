"""The new-project wizard when the answer to "Create and start Discovery" never comes, or the server says the
project already exists, at phone and desktop widths: the button stops spinning and says what happened, and when the
server's project list shows a project for the folder that was entered or for the same name, the message offers it as
a link — "Open the project <name>" with the folder it found named in the line — and the person opens it. Nothing
navigates by itself: no page jumps while the person types or while the button says "Creating", and a lookup that
answers late belongs to the press that started it, so it never adds a link to a later press's message.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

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
LINK = "Open the project Invoice reconciler"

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
    page.get_by_role("group", name="Project type").wait_for()  # step 1's Next asks the folder check before it advances
    page.get_by_role("button", name="Next", exact=True).click()
    page.locator("#w-msg").wait_for()
    page.locator("#w-msg").fill(message)


def create_button(page):
    return page.get_by_role("button", name="Create and start Discovery")


def make_project(base, repo, name=NAME):
    """Create the project behind the browser's back, the way a request that already landed would have."""
    r = httpx.post(f"{base}/v1/projects", json={"name": name, "repo_path": repo, "create_repo": True,
                                                "project_type": ["generic"]}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()


def project_json(repo, name=NAME, pid=SLUG):
    """A project-list answer holding this project, for a held lookup to be released with."""
    return json.dumps({"items": [{"id": pid, "name": name, "repo_path": repo,
                                  "current_phase": "discovery"}]})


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
def test_when_the_connection_comes_back_the_lost_project_is_offered_as_a_link(browser, app, size):
    """After the lost answer the project may well exist (the request landed before the drop). When the lookup finds
    it the wizard offers it as a link — it does not open it by itself: the person stays on the wizard until they
    click, and the link names the folder it found."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)  # the press never lands
        else:
            held_get.append(route)  # the lookup of the project waits

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        page.context.set_offline(False)  # the connection is back
        for route in held_get:
            route.continue_()  # the lookup answers with the project that is now there
        # the link is offered, with the folder it found named in the line
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)
        page.get_by_role("alert").filter(has_text=repo).wait_for()
        # nothing navigates by itself: the person is still on the wizard
        assert page.url.endswith("/#/new"), page.url
        page.screenshot(path=str(tmp_path / f"wizard-lost-link-{size}.png"))
        # the person opens it: the press carried a first message, so the link leads to Discovery
        page.get_by_role("link", name=LINK).click()
        until(lambda: page.url.endswith(f"/p/{SLUG}/discovery"), "the project opened from the link",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl, .main .ptitle, .main .page-h h1", has_text=NAME).first.wait_for()
    finally:
        close_page(page)
        ctx.close()


def test_a_lookup_that_failed_is_repeated_when_the_connection_comes_back(browser, app):
    """The first lookup of the lost project fails — the connection is down, so nothing comes back. One failed lookup
    must not end the search: when the connection comes back the wizard looks again, and then the link comes."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)  # the press never lands
        else:
            held_get.append(route)  # the lookup waits

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        held_get[0].abort()  # the first lookup fails: the connection is down and the request cannot come back
        # a failed lookup offers nothing: the message stays as it is
        with pytest.raises(AssertionError):
            until(lambda: page.get_by_role("link", name=LINK).count() > 0, "a failed lookup offered a link",
                  wait_s=3, observe=lambda: page.get_by_role("link", name=LINK).count(), pump=pump(page))
        page.context.set_offline(False)  # the connection is back: the wizard looks again
        until(lambda: len(held_get) > 1, "the wizard did not look again when the connection came back",
              observe=lambda: len(held_get), pump=pump(page))
        for route in held_get[1:]:
            route.continue_()  # this time the lookup reaches the server
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)
        page.get_by_role("alert").filter(has_text=repo).wait_for()  # the line names the folder it found
        assert page.url.endswith("/#/new"), page.url  # nothing opened by itself
        page.screenshot(path=str(tmp_path / "wizard-lookup-repeated.png"))
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_already_exists_links_to_that_project(browser, app, size):
    """The project exists for the folder (an earlier press landed): the "already exists" message offers a way on —
    a link that names the project and the folder it found, and opens that project when the person clicks it."""
    base, repo, tmp_path = app
    make_project(base, repo)
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text="already exists").wait_for()
        link = page.get_by_role("link", name=LINK)
        link.wait_for()
        page.get_by_role("alert").filter(has_text=repo).wait_for()  # the folder is named in the line
        link.scroll_into_view_if_needed()  # the message and the link are below the fold on a phone
        page.screenshot(path=str(tmp_path / f"wizard-exists-link-{size}.png"))
        link.click()
        until(lambda: page.url.endswith(f"/p/{SLUG}"), "the project opened from the link",
              observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl, .main .ptitle, .main .page-h h1", has_text=NAME).first.wait_for()
    finally:
        close_page(page)
        ctx.close()


def test_already_exists_links_to_the_project_the_name_makes(browser, app):
    """The server answers "already exists" for the id the typed name makes: that project is the one of the message. A
    stranger may sit on the folder that was typed — the server did not complain about it — so the id wins and the link
    leads to the project the message names, on the folder it was found on."""
    base, repo, tmp_path = app
    elsewhere = str((tmp_path.parent / f"{tmp_path.name}-elsewhere-repo").resolve())
    make_project(base, elsewhere)  # the project the typed name makes, on another folder
    make_project(base, repo, name="Other thing")  # a stranger sits on the folder that was typed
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
        until(lambda: held_get, "the press never looked for the project", observe=lambda: len(held_get),
              pump=pump(page))
        for route in held_get:
            route.continue_()  # the lookup answers with the real list: both projects are in it
        # the link is the project the server named, not the stranger on the typed folder
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)
        assert page.get_by_role("link", name="Open the project Other thing").count() == 0
        page.get_by_role("alert").filter(has_text=elsewhere).wait_for()  # the line names where it was found
        assert page.url.endswith("/#/new"), page.url  # nothing opened by itself
        page.screenshot(path=str(tmp_path / "wizard-exists-id-over-folder.png"))
    finally:
        close_page(page)
        ctx.close()


def test_a_project_on_the_typed_folder_is_offered_under_its_own_name(browser, app):
    """The answer was lost and the lookup finds a project that sits on the folder that was typed but carries another
    name and another id: the folder is the press's own, so the link is offered — naming the project it found. Nothing
    else in the answer recognises it: the id its name makes is not there, so only the folder match can find it."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)  # the press never lands
        else:
            held_get.append(route)  # the lookup waits

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        page.context.set_offline(False)
        for route in held_get:
            route.fulfill(status=200, content_type="application/json",
                          body=project_json(repo, name="Renamed thing", pid="renamed-thing"))
        link = page.get_by_role("link", name="Open the project Renamed thing")
        link.wait_for(timeout=15000)  # the folder match finds it, under the name it has
        page.get_by_role("alert").filter(has_text=repo).wait_for()  # the line names the folder it found
        assert page.url.endswith("/#/new"), page.url  # nothing opened by itself
        page.screenshot(path=str(tmp_path / "wizard-folder-under-another-name.png"))
    finally:
        close_page(page)
        ctx.close()


def test_a_project_of_another_name_and_folder_is_not_offered(browser, app):
    """The answer was lost and the only project the lookup finds is of another name for another folder: it is not the
    project of the press, so no link is offered and the message stays — the person is not pointed at a stranger."""
    base, repo, tmp_path = app
    other = str((tmp_path.parent / f"{tmp_path.name}-other-repo").resolve())
    make_project(base, other, name="Other thing")  # a project of another name for another folder
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_get.append(route)  # the lookup waits

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        page.context.set_offline(False)
        for route in held_get:
            route.fulfill(status=200, content_type="application/json", body=project_json(other, name="Other thing",
                                                                                         pid="other-thing"))
        # the answered lookup found only a stranger: no link, the message stays, nothing opened. Any "Open the
        # project" link would point at the stranger, so the check is on the link, not on one name.
        offered = page.get_by_role("link").filter(has_text="Open the project")
        with pytest.raises(AssertionError):
            until(lambda: offered.count() > 0,
                  "a stranger project was offered as a link", wait_s=5,
                  observe=lambda: offered.count(), pump=pump(page))
        assert page.url.endswith("/#/new"), page.url
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
    finally:
        close_page(page)
        ctx.close()


def test_the_same_name_on_another_folder_offers_a_link_that_names_its_folder(browser, app):
    """Finding 1's probe: a project "Invoice reconciler" exists on folder A; the person presses the same name on
    folder B and the answer is lost. The lookup finds A by its name, so a link is offered — but it names the folder A
    was found on, not the folder B that was pressed, so the person sees which project it is and is not sent to a
    stranger's Discovery. Nothing opens by itself."""
    base, _, tmp_path = app
    folder_a = str((tmp_path.parent / f"{tmp_path.name}-folder-a").resolve())
    folder_b = str((tmp_path.parent / f"{tmp_path.name}-folder-b").resolve())
    make_project(base, folder_a)  # the project exists on folder A
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)  # the press on folder B never lands
        else:
            held_get.append(route)  # the lookup waits

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, folder_b)  # the person presses the same name on folder B
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        page.context.set_offline(False)
        for route in held_get:
            route.fulfill(status=200, content_type="application/json", body=project_json(folder_a))
        # the link comes (the name matches), naming the folder A it was found on — not the folder B that was pressed
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)
        page.get_by_role("alert").filter(has_text=folder_a).wait_for()
        # nothing opened by itself: the person is still on the wizard
        assert page.url.endswith("/#/new"), page.url
        page.screenshot(path=str(tmp_path / "wizard-same-name-other-folder.png"))
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_a_typed_folder_that_is_a_link_offers_the_project_of_its_target(browser, app, tmp_path, size):
    """The person types a folder that is a symlink: the server keeps the real path of the target, so comparing the
    typed text with the stored path never matches. The lookup finds the project by the id its name makes and offers
    it as a link — naming the real folder it found — and the person opens it."""
    base, _, tmp_path = app
    target = str((tmp_path.parent / f"{tmp_path.name}-target-repo").resolve())
    link = tmp_path.parent / f"{tmp_path.name}-link-repo"
    link.symlink_to(target)
    make_project(base, str(link))  # the server resolved the link and stored the target's real path
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_get.append(route)

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, str(link))
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        page.context.set_offline(False)
        for route in held_get:
            route.fulfill(status=200, content_type="application/json", body=project_json(target))
        # the typed link never equals the stored target, so the name match finds it; the real folder is named
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)
        page.get_by_role("alert").filter(has_text=target).wait_for()
        assert page.url.endswith("/#/new"), page.url
        page.get_by_role("link", name=LINK).click()
        until(lambda: page.url.endswith(f"/p/{SLUG}/discovery"), "the project of the typed link never opened",
              wait_s=10, observe=lambda: page.url, pump=pump(page))
        page.locator(".top > .ttl, .main .ptitle, .main .page-h h1", has_text=NAME).first.wait_for()
        page.screenshot(path=str(tmp_path / f"wizard-link-offered-{size}.png"))
    finally:
        close_page(page)
        ctx.close()


def test_an_edit_keeps_the_message_and_the_link_still_comes(browser, app):
    """The answer was lost and the person edits the form while the lookup is under way: the message stays (it belongs
    to the press, not to the form's current text), nothing jumps, and when the lookup answers the link comes — the
    typed text is untouched."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_post, held_get = [], []

    def hold(route):
        if route.request.method == "POST":
            held_post.append(route)
        else:
            held_get.append(route)  # the lookup waits: the person edits while it is under way

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()
        page.get_by_role("button", name="Creating").wait_for()
        page.context.set_offline(True)
        page.get_by_role("alert").filter(has_text=LOST).wait_for()
        until(lambda: held_get, "the wizard never looked for the lost project", observe=lambda: len(held_get),
              pump=pump(page))
        make_project(base, repo)  # the request had landed: the project exists for the typed folder
        page.locator("#w-msg").fill("A different first message")  # the person edits while the lookup is under way
        page.get_by_role("alert").filter(has_text=LOST).wait_for()  # the message stays
        page.context.set_offline(False)  # the connection is back: the held lookup can now reach the server
        for route in held_get:
            route.continue_()  # the lookup answers
        page.get_by_role("link", name=LINK).wait_for(timeout=15000)  # the link comes when the lookup answers
        assert page.url.endswith("/#/new"), page.url  # and nothing jumped
        assert page.locator("#w-msg").input_value() == "A different first message"  # the typed text stays
        page.screenshot(path=str(tmp_path / "wizard-edit-keeps-link.png"))
    finally:
        close_page(page)
        ctx.close()


def test_a_late_lookup_does_not_link_a_later_press(browser, app):
    """The nit: a slow lookup from an earlier press must not add its link to a later press's message. The first press
    gets an "already exists" message and its lookup is held; the person presses again and gets a new message; when
    the first lookup answers it belongs to the earlier press, so the later message stays without a link."""
    base, repo, tmp_path = app
    make_project(base, repo)  # the project exists: every press is answered "already exists"
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    held_get = []

    def hold(route):
        if route.request.method == "GET":
            held_get.append(route)  # the lookup of the link waits
        else:
            route.continue_()  # the press reaches the server: it answers 409 already exists

    try:
        page.route("**/v1/projects", hold)
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        create_button(page).click()  # the first press
        page.get_by_role("alert").filter(has_text="already exists").wait_for(timeout=5000)
        until(lambda: len(held_get) == 1, "the first press never looked for the project",
              observe=lambda: len(held_get), pump=pump(page))
        create_button(page).click()  # the person presses again: a new message, a new lookup
        until(lambda: len(held_get) == 2, "the second press never looked for the project",
              observe=lambda: len(held_get), pump=pump(page))
        page.get_by_role("alert").filter(has_text="already exists").wait_for(timeout=5000)
        # release the FIRST press's lookup, answered with the project: it belongs to the earlier press
        held_get[0].fulfill(status=200, content_type="application/json", body=project_json(repo))
        # its link must not appear on the later press's message — a bounded window, longer than the lookup needs
        with pytest.raises(AssertionError):
            until(lambda: page.get_by_role("link", name=LINK).count() > 0,
                  "the earlier press's lookup linked the later press's message", wait_s=5,
                  observe=lambda: page.get_by_role("link", name=LINK).count(), pump=pump(page))
        page.get_by_role("alert").filter(has_text="already exists").wait_for()  # the later message stays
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
        assert page.get_by_role("link", name=LINK).count() == 0, "the link came before its lookup"
        for route in held_get:
            route.continue_()
        page.get_by_role("link", name=LINK).wait_for(timeout=5000)
        page.screenshot(path=str(tmp_path / "wizard-exists-message-first.png"))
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
            until(lambda: page.get_by_role("link", name=LINK).count() > 0,
                  "the lookup brought a link for a project it did not find", wait_s=5,
                  observe=lambda: page.get_by_role("link", name=LINK).count(), pump=pump(page))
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


def test_pressing_create_while_offline_sends_the_request_and_says_the_answer_did_not_come(browser, app):
    """Finding 4: there is no browser-hint pre-check any more. The device is offline when Create is pressed, the
    request still goes out, it cannot come back, and the message says the answer did not come — the project may have
    been created anyway. It must not claim "Nothing was created": an earlier press may have landed."""
    base, repo, tmp_path = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        fill_wizard(page, repo)
        page.context.set_offline(True)
        create_button(page).click()
        page.get_by_role("alert").filter(has_text=LOST).wait_for(timeout=8000)
        create_button(page).wait_for(timeout=5000)  # the button is usable again
        assert page.get_by_text("Nothing was created").count() == 0, "the old offline claim is back"
        page.screenshot(path=str(tmp_path / "wizard-offline-press.png"))
    finally:
        close_page(page)
        ctx.close()