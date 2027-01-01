"""The new-project wizard's source form on the last step: material typed but not added with Add survives Back and
Next, and Create does not drop it silently — it keeps the person on the step and says to press Add, naming the tab
the material waits on even when it sits on a hidden one. The form itself works as before: Add adds the draft, a
worked add clears the added tab's fields and the Note field it consumed, and Create then carries the added source.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json

import pytest

from moshpit.api import create_app
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_routes import close_page
from tests.ui_server import serve

NAME = "Typed material"
LINK = "https://wiki.example.com/invoice-plan"  # a fake link: the fetcher never runs, Create only stores the draft
NOTE_TEXT = "The call said the reconciler must read the mail folder twice a day."
REF_TEXT = "The invoice plan wiki page"  # a search or id typed on the Search or id tab
SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}


@pytest.fixture
def app(tmp_path):
    """A served app with an empty database. The repo folder is a sibling of the database folder: the database's
    folder is denied for new projects, and the sibling survives the autouse cleanup of `tmp_path`'s neighbours."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    repo = str((tmp_path.parent / f"{tmp_path.name}-src-repo").resolve())
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, repo


def step_three(page, repo):
    """The wizard's step 3, where the source form lives: name and repo filled on step 1, type and limits left at
    their defaults on step 2 (step 1's Next asks the folder check first, so the wait for the agents field covers
    the answer). Returns the source form."""
    page.locator("#w-name").fill(NAME)
    page.locator("#w-repo").fill(repo)
    page.get_by_role("button", name="Next", exact=True).click()
    page.locator("#w-agents").wait_for()  # step 2 has rendered
    page.get_by_role("button", name="Next", exact=True).click()
    form = page.locator(".src-form")
    form.wait_for()
    return form


def back_and_next(page):
    """Back to step 2 and Next again: the source form is unmounted and mounted again between the two presses."""
    page.get_by_role("button", name="Back").click()
    page.locator("#w-agents").wait_for()  # step 2 has rendered, step 3 is gone
    page.get_by_role("button", name="Next", exact=True).click()
    form = page.locator(".src-form")
    form.wait_for()
    return form


@pytest.mark.parametrize("size", list(SIZES))
def test_typed_links_survive_back_and_next(browser, app, size):
    """A link typed but not added with Add stays in the Links field across Back and Next, still offered as a fresh
    link with its Add button on."""
    base, repo = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        form = step_three(page, repo)
        form.get_by_label("Links", exact=True).fill(LINK)
        form = back_and_next(page)
        assert form.get_by_label("Links", exact=True).input_value() == LINK, \
            "the typed link did not survive Back and Next"
        assert form.get_by_role("button", name="Add link").is_enabled(), \
            "the typed link is no longer offered as fresh"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("size", list(SIZES))
def test_typed_notes_survive_back_and_next(browser, app, size):
    """Notes typed but not added with Add stay across Back and Next: the Notes tab is still the tab, the text and
    the title are still there."""
    base, repo = app
    ctx = browser.new_context(viewport=SIZES[size])
    page = ctx.new_page()
    try:
        page.goto(f"{base}/#/new")
        form = step_three(page, repo)
        form.get_by_role("tab", name="Notes").click()
        form.get_by_label("Text", exact=True).fill(NOTE_TEXT)
        form.get_by_label("Note", exact=True).fill("The call")
        form = back_and_next(page)
        assert form.get_by_role("tab", name="Notes").get_attribute("aria-selected") == "true", \
            "the Notes tab did not survive Back and Next"
        assert form.get_by_label("Text", exact=True).input_value() == NOTE_TEXT, \
            "the typed notes did not survive Back and Next"
        assert form.get_by_label("Note", exact=True).input_value() == "The call", \
            "the typed title did not survive Back and Next"
    finally:
        close_page(page)
        ctx.close()


def test_create_does_not_drop_typed_material_silently(browser, app):
    """Create with a draft that waits does not drop it: no request goes out, the wizard keeps the person on the
    step and says to press Add. Pressing Add adds the source, and Create then carries it and lands on the project."""
    base, repo = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    posts = []

    def record(route):
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    try:
        page.route("**/v1/projects", record)
        page.goto(f"{base}/#/new")
        form = step_three(page, repo)
        form.get_by_label("Links", exact=True).fill(LINK)
        # the word is tied to the press: a waiting draft is silent until Create is pressed
        assert page.get_by_role("alert").count() == 0, "the alert shows before the Create press"

        page.get_by_role("button", name="Create project").click()
        # The word comes with the press (about 0 s); 5 s is the safety net, and on the fault no word ever comes.
        alert = page.get_by_role("alert")
        alert.wait_for(timeout=5000)
        assert "press add" in alert.inner_text().lower(), f"the alert does not say to press Add: {alert.inner_text()!r}"
        assert not posts, f"Create went ahead and dropped the typed material: {posts}"
        assert "/p/" not in page.url, f"Create navigated away with the material dropped: {page.url}"

        # tied to the step too: Back leaves step 3 and the alert with it, Next brings both back
        page.get_by_role("button", name="Back").click()
        page.locator("#w-agents").wait_for()
        assert page.get_by_role("alert").count() == 0, "the alert shows off step 3"
        page.get_by_role("button", name="Next", exact=True).click()
        form = page.locator(".src-form")
        form.wait_for()
        assert page.get_by_role("alert").count() == 1, "coming back to step 3 loses the word"

        form.get_by_role("button", name="Add link").click()  # the draft is added: the chip lists it, the fields clear
        page.get_by_role("button", name="Remove source").wait_for()
        assert form.get_by_label("Links", exact=True).input_value() == "", "a worked add clears the Links field"
        assert page.get_by_role("alert").count() == 0, "the alert stays after Add took the draft"

        # a link already added is not waiting material: type it again, and Create creates instead of asking
        form.get_by_label("Links", exact=True).fill(LINK)
        page.get_by_role("button", name="Create project").click()
        # the create POST answers in well under a second locally; 5 s is the safety net
        page.wait_for_url(lambda url: "/p/" in url, timeout=5000)
        assert posts and any(s.get("kind") == "link" and s.get("ref") == LINK for s in posts[-1].get("sources", [])), \
            f"the create did not carry the added source: {posts}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize(
    ("tab", "field", "typed", "switch_to", "named"),
    [
        ("Links", "Links", LINK, "Notes", "Links"),
        ("Notes", "Text", NOTE_TEXT, "Links", "Notes"),
        ("Search or id", "Search or id", REF_TEXT, "Links", "Search or id"),
    ],
    ids=["hidden-link", "hidden-notes", "hidden-search-or-id"],
)
def test_create_names_the_hidden_tab_that_holds_typed_material(browser, app, tab, field, typed, switch_to, named):
    """Review round 1: Create still drops typed material without a word when it sits on another tab of the source
    form — draftReady looked only at the selected tab. Type under one tab, switch to another, press Create: the
    check must ask all three fields (new links, notes, search or id) and name the waiting tab. No project is
    created while the material waits."""
    base, repo = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    posts = []

    def record(route):
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    try:
        page.route("**/v1/projects", record)
        page.goto(f"{base}/#/new")
        form = step_three(page, repo)
        form.get_by_role("tab", name=tab).click()
        form.get_by_label(field, exact=True).fill(typed)
        form.get_by_role("tab", name=switch_to).click()  # the material now sits on a hidden tab
        page.get_by_role("button", name="Create project").click()
        # The word comes with the press (about 0 s); 5 s is the safety net, and on the fault no word ever comes.
        alert = page.get_by_role("alert")
        alert.wait_for(timeout=5000)
        text = alert.inner_text().lower()
        assert named.lower() in text, f"the alert does not name the {named} tab: {alert.inner_text()!r}"
        assert "press add" in text, f"the alert does not say to press Add: {alert.inner_text()!r}"
        assert not posts, f"Create went ahead and dropped the typed material on a hidden tab: {posts}"
        assert "/p/" not in page.url, f"Create navigated away with the material dropped: {page.url}"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize(
    ("kept_tab", "kept_field", "kept_value", "added_tab", "added_field", "added_value", "add_name", "kept_named"),
    [
        ("Links", "Links", LINK, "Notes", "Text", NOTE_TEXT, "Add", "Links"),
        ("Notes", "Text", NOTE_TEXT, "Links", "Links", LINK, "Add link", "Notes"),
        ("Notes", "Text", NOTE_TEXT, "Search or id", "Search or id", REF_TEXT, "Add", "Notes"),
    ],
    ids=["add-notes-keeps-links", "add-link-keeps-notes", "add-ref-keeps-notes"],
)
def test_worked_add_keeps_material_on_the_other_tab(
    browser, app, kept_tab, kept_field, kept_value, added_tab, added_field, added_value, add_name, kept_named
):
    """Review round 2: Add cleared every field no matter which tab it added on, so material typed on the other tab
    was erased without a word and the next Create went through without it. The worked add must clear only the added
    tab's fields and the Note field it consumed: the other tab's material survives, still waits, and still blocks
    Create until it is added or cleared."""
    base, repo = app
    ctx = browser.new_context(viewport=SIZES["desktop"])
    page = ctx.new_page()
    posts = []

    def record(route):
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    try:
        page.route("**/v1/projects", record)
        page.goto(f"{base}/#/new")
        form = step_three(page, repo)
        # material on two tabs: one that stays, one the add below consumes
        form.get_by_role("tab", name=kept_tab).click()
        form.get_by_label(kept_field, exact=True).fill(kept_value)
        form.get_by_label("Note", exact=True).fill("The call")
        form.get_by_role("tab", name=added_tab).click()
        form.get_by_label(added_field, exact=True).fill(added_value)
        page.get_by_role("button", name="Create project").click()
        # The word comes with the press (about 0 s); 5 s is the safety net, and on the fault no word ever comes.
        alert = page.get_by_role("alert")
        alert.wait_for(timeout=5000)
        assert "press add" in alert.inner_text().lower(), f"the alert does not say to press Add: {alert.inner_text()!r}"
        assert not posts, f"Create went ahead with both drafts waiting: {posts}"

        form.get_by_role("button", name=add_name, exact=True).click()
        page.get_by_role("button", name="Remove source").wait_for()
        # the consumed draft clears its own fields: the Note it took and the added tab's field
        assert form.get_by_label("Note", exact=True).input_value() == "", \
            f"a worked add on {added_tab} did not clear the Note field it consumed"
        assert form.get_by_label(added_field, exact=True).input_value() == "", \
            "a worked add did not clear the field of the tab it added"
        # the fault: the add erased the material typed on the other tab as well, without a word
        form.get_by_role("tab", name=kept_tab).click()
        assert form.get_by_label(kept_field, exact=True).input_value() == kept_value, \
            f"Add on the {added_tab} tab erased the {kept_tab} material"
        # the kept material still waits: the word stays up and names the kept tab
        assert alert.count() == 1, "the waiting word disappeared after a partial add"
        assert kept_named.lower() in alert.inner_text().lower(), \
            f"the alert does not name the {kept_named} tab: {alert.inner_text()!r}"
        # Create still does not go through while the kept material waits
        page.get_by_role("button", name="Create project").click()
        assert not posts, f"Create went ahead and dropped the kept material: {posts}"
        assert "/p/" not in page.url, f"Create navigated away with the kept material dropped: {page.url}"
    finally:
        close_page(page)
        ctx.close()
