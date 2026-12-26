"""The Discovery add form: a refused add keeps what the operator typed and can be pressed again, an add that worked
clears it, and the kind sent is the kind the select shows. Phone 390 px and desktop 1280 px.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
VIEWPORTS = [(PHONE, True, "390px"), (DESKTOP, False, "1280px")]
BASE = f"/v1/projects/{DEMO_ID}"
ADD_PATHS = [f"{BASE}/discovery/sources", f"{BASE}/discovery/sources/links"]  # one add, and the paste-many add
REFUSED = json.dumps({"detail": "the source could not be saved"})
SAVED = json.dumps({"source": {"id": "S-001", "kind": "text", "status": "fetched"}, "fetch": None})
LINKS = "https://example.invalid/one\nhttps://example.invalid/two"
NOTES = "A call transcript: two decisions, one open question."
REF = "subject:kickoff"
NOTE = "What to look for"
FIELDS = {"Notes": "Text", "Search or id": "Search or id", "Links": "Links"}  # tab -> the field it types into
MODES = [("Notes", NOTES), ("Search or id", REF), ("Links", LINKS)]


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("sources")
    seed_demo(tmp / "m.db", tmp / "repo")
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


def open_form(browser, base_url, tab, viewport, *, mobile):
    """The Discovery screen with the add form open on `tab`. Every add POST is held by the test: a real add writes
    into the project repo and starts the fetcher."""
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    posts: list = []
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        card = page.locator("section.card").filter(has=page.locator(".src-form"))  # the Sources card
        form = card.locator(".src-form")
        form.wait_for()
        form.get_by_role("tab", name=tab).click()
    except Exception:
        ctx.close()
        raise
    return ctx, page, card, form, posts


def hold_adds(page, posts):
    """Hold every add POST, so the test says when it is refused or saved. The page's own GETs go through."""
    held: list = []

    def hold(route):
        if route.request.method != "POST" or urlparse(route.request.url).path not in ADD_PATHS:
            route.continue_()
            return
        posts.append(route.request)
        held.append(route)

    for path in ADD_PATHS:
        page.route(f"**{path}", hold)
    return held


def fill(form, tab, value):
    form.get_by_label(FIELDS[tab], exact=True).fill(value)


def typed(form):
    """What the operator has typed: the fields that hold something, {(aria-label): value}. Empty after a worked
    add, and unchanged by a refused one."""
    out = {}
    for label in ("Links", "Text", "Search or id", "Note"):
        el = form.get_by_label(label, exact=True)
        if el.count() and (v := el.input_value()):
            out[label] = v
    return out


def kinds_of(page, form):
    """The kind select's option values and its own value, once the project's kinds have arrived."""
    sel = form.get_by_label("Source kind", exact=True)
    until(lambda: sel.locator("option").count() > 1, "the project's kinds are in the select",
          observe=lambda: sel.locator("option").all_inner_texts(), pump=pump(page))
    return sel.locator("option").evaluate_all("els => els.map(o => o.value)"), sel.input_value()


@pytest.mark.parametrize("viewport,mobile,label", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
@pytest.mark.parametrize("tab,value", MODES, ids=[m[0] for m in MODES])
def test_a_refused_add_keeps_what_was_typed(browser, base_url, tab, value, viewport, mobile, label):
    """A refused add shows its reason where the operator acts and keeps every field, so the next press sends the
    same thing again. Only an add that worked clears the form."""
    ctx, page, card, form, posts = open_form(browser, base_url, tab, viewport, mobile=mobile)
    try:
        held = hold_adds(page, posts)
        fill(form, tab, value)
        form.get_by_label("Note", exact=True).fill(NOTE)
        want = typed(form)
        add = form.get_by_role("button", name="Add")
        until(lambda: add.is_enabled(), "Add is enabled once something is typed")
        add.click()
        until(lambda: held, "the add is on its way", pump=pump(page))
        held.pop(0).fulfill(status=500, content_type="application/json", body=REFUSED)
        alert = card.get_by_role("alert")
        alert.wait_for()
        assert "the source could not be saved" in alert.inner_text(), f"no reason shown: {alert.inner_text()!r}"
        assert typed(form) == want, f"a refused add threw the typed text away: {typed(form)} != {want}"
        assert add.is_enabled(), "the operator cannot press Add again after a refused add"

        add.click()  # the same add again, with the text that is still there
        until(lambda: len(posts) == 2, "the add after the refusal", pump=pump(page))
        held.pop(0).fulfill(status=201, content_type="application/json", body=SAVED)
        until(lambda: typed(form) == {}, "an add that worked clears the form", pump=pump(page),
              observe=lambda: typed(form))
        assert posts[1].post_data == posts[0].post_data, \
            f"the add after the refusal did not carry the same thing: {posts[1].post_data} != {posts[0].post_data}"
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport,mobile,label", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
@pytest.mark.parametrize("tab,value", MODES, ids=[m[0] for m in MODES])
def test_an_add_that_worked_clears_the_form_and_sends_what_was_typed(browser, base_url, tab, value, viewport, mobile,
                                                                     label):
    ctx, page, card, form, posts = open_form(browser, base_url, tab, viewport, mobile=mobile)
    try:
        held = hold_adds(page, posts)
        fill(form, tab, value)
        form.get_by_label("Note", exact=True).fill(NOTE)
        add = form.get_by_role("button", name="Add")
        until(lambda: add.is_enabled(), "Add is enabled once something is typed")
        add.click()
        until(lambda: held, "the add is on its way", pump=pump(page))
        held.pop(0).fulfill(status=201, content_type="application/json", body=SAVED)
        until(lambda: typed(form) == {}, "the form is cleared once the add worked", pump=pump(page),
              observe=lambda: typed(form))
        assert card.get_by_role("alert").count() == 0, "an add that worked shows an error"
        sent = json.loads(posts[0].post_data)
        assert sent["note"] == NOTE, f"the note went as {sent['note']!r}"
        if tab == "Links":
            assert posts[0].url.endswith("/discovery/sources/links"), f"the pasted links went to {posts[0].url}"
            assert sent == {"text": LINKS, "note": NOTE}, f"the pasted links went as {sent}"
        elif tab == "Notes":
            assert sent == {"kind": "text", "ref": NOTE, "note": NOTE, "text": NOTES}, f"the notes went as {sent}"
        else:
            assert sent["ref"] == REF, f"the search or id went as {sent}"
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport,mobile,label", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
def test_the_kind_sent_is_the_kind_the_select_shows(browser, base_url, viewport, mobile, label):
    """The kinds arrive after the first paint, so the select can hold a value none of its options has: pressing Add
    without touching it must send the kind it shows (the first one), and a kind the operator chose goes as chosen."""
    ctx, page, card, form, posts = open_form(browser, base_url, "Search or id", viewport, mobile=mobile)
    try:
        held = hold_adds(page, posts)
        options, shown = kinds_of(page, form)
        assert shown in options, f"the select holds {shown!r}, which is none of its options {options}"
        assert shown == options[0], f"the select shows its first kind, {options[0]!r}, not {shown!r}"
        form.get_by_label("Search or id", exact=True).fill(REF)
        form.get_by_role("button", name="Add").click()
        until(lambda: held, "the add is on its way", pump=pump(page))
        held.pop(0).fulfill(status=201, content_type="application/json", body=SAVED)
        until(lambda: typed(form) == {}, "the form is cleared once the add worked", pump=pump(page))
        sent = json.loads(posts[0].post_data)
        assert sent["kind"] == shown, f"the select shows {shown!r} but the add sent {sent['kind']!r}"

        sel = form.get_by_label("Source kind", exact=True)
        sel.select_option("gmail")
        form.get_by_label("Search or id", exact=True).fill(REF)
        form.get_by_role("button", name="Add").click()
        until(lambda: len(posts) == 2, "the add after choosing a kind", pump=pump(page))
        held.pop(0).fulfill(status=201, content_type="application/json", body=SAVED)
        chosen = json.loads(posts[1].post_data)
        assert chosen["kind"] == "gmail", f"the chosen kind went as {chosen['kind']!r}"
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport,mobile,label", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
def test_the_hint_is_the_one_of_the_shown_kind(browser, base_url, viewport, mobile, label):
    """The kinds arrive after the first paint: the hint in the field belongs to the kind the select shows."""
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    try:
        reads: list = []
        page.route(f"**{BASE}/discovery/sources", reads.append)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        form = page.locator(".src-form")
        form.get_by_role("tab", name="Search or id").click()
        until(lambda: reads, "the sources read is held", pump=pump(page))
        for route in reads:
            route.continue_()
        _, shown = kinds_of(page, form)
        listed = page.request.get(f"{base_url}{BASE}/discovery/sources").json()["kinds"]
        hint = next(k["hint"] for k in listed if k["id"] == shown)
        assert form.get_by_label("Search or id", exact=True).get_attribute("placeholder") == hint
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport,mobile,label", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
@pytest.mark.parametrize("tab,value", [m for m in MODES if m[0] != "Notes"], ids=["ref", "links"])
def test_a_saved_source_whose_fetch_did_not_start_clears_the_form_and_says_why(browser, base_url, tab, value,
                                                                               viewport, mobile, label):
    """The source is saved, so nothing is left to press again; the reason the fetcher did not start is shown."""
    ctx, page, card, form, posts = open_form(browser, base_url, tab, viewport, mobile=mobile)
    try:
        held = hold_adds(page, posts)
        fill(form, tab, value)
        form.get_by_role("button", name="Add").click()
        until(lambda: held, "the add is on its way", pump=pump(page))
        held.pop(0).fulfill(status=201, content_type="application/json", body=json.dumps(
            {**json.loads(SAVED), "added": [], "skipped": [], "fetch": None, "fetch_error": "no free fetcher"}))
        alert = card.get_by_role("alert")
        alert.wait_for()
        assert "Saved, but the fetch did not start: no free fetcher" in alert.inner_text()
        until(lambda: typed(form) == {}, "the form is cleared", pump=pump(page), observe=lambda: typed(form))
    finally:
        close_page(page)


def test_a_retry_of_a_source_takes_the_old_fetch_message_away(browser, base_url):
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    try:
        def with_a_failed_row(route):  # the card's rows come with the Discovery read
            body = route.fetch().json()
            body["sources"] = [{"id": "S-009", "kind": "text", "status": "failed", "ref": "x", "error": "no"}]
            route.fulfill(json=body)

        page.route(f"**{BASE}/discovery", with_a_failed_row)
        page.route(f"**{BASE}/discovery/sources", lambda r: r.continue_() if r.request.method == "GET"
                   else r.fulfill(status=201, json={**json.loads(SAVED), "fetch_error": "no free fetcher"}))
        page.route(f"**{BASE}/discovery/sources/S-009/retry", lambda r: r.fulfill(status=202, json={}))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        card = page.locator("section.card").filter(has=page.locator(".src-form"))
        card.get_by_role("tab", name="Search or id").click()
        card.get_by_label("Search or id", exact=True).fill(REF)
        card.get_by_role("button", name="Add", exact=True).click()
        alert = card.get_by_role("alert")
        alert.wait_for()
        card.get_by_role("button", name="Retry").click()
        alert.wait_for(state="detached")
    finally:
        close_page(page)
