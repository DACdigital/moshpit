"""The card on a project's home where the operator reviews and adopts commands.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os
import re
from pathlib import Path

import pytest

from moshpit import commands, db
from moshpit.flow import testline
from tests.command_store import accept as accept_all
from tests.conftest import run_git
from tests.command_store import offer_setting, set_setting
from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.ui_server import serve
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
CHANGED = "This proposal changed since you opened it"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("command-review")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        yield base, path, app


def change(path, *statements, propose=()):
    """Start from an empty store, then run `statements` and propose the (name, text) pairs."""
    conn = db.connect(path)
    conn.execute("DELETE FROM command_proposal")
    conn.execute("DELETE FROM project_command")
    conn.execute("DELETE FROM repo_command")
    conn.execute("DELETE FROM project_setting")
    for sql, args in statements:
        conn.execute(sql, args)
    for name, text in propose:
        commands.propose(conn, DEMO_ID, name, text, ".moshpit/project.yaml", "0123456789abcdef", "migrated: not approved")
    conn.commit()
    conn.close()


def something_happened(server):
    """A project event of any kind: the open page loads its data again."""
    server[2].state.bus.publish({"kind": "project", "project_id": DEMO_ID})


def stored(path, name):
    conn = db.connect(path)
    try:
        return commands.get(conn, DEMO_ID, name)
    finally:
        conn.close()


@pytest.fixture
def open_home(server, browser):  # noqa: F811
    pages = []

    def go(width=1280):
        page = browser.new_page(viewport={"width": width, "height": 800})
        pages.append(page)
        page.goto(f"{server[0]}/#/p/{DEMO_ID}/")
        return page, page.get_by_role("region", name="Commands to review")

    yield go
    for page in pages:
        close_page(page)


def test_a_proposal_shows_its_line_and_what_would_be_stored(server, open_home):
    change(server[1], propose=[("setup", 'uv sync "--group  dev"'), ("test", "make a && make b")])
    _, card = open_home()
    setup = card.get_by_role("group", name="Proposed command setup")
    assert setup.locator(".cmd-line").inner_text() == 'uv sync "--group  dev"'  # both spaces kept
    assert setup.locator(".cmd-argv li").all_inner_texts() == ["uv", "sync", "--group  dev"]
    assert "project.yaml" in setup.inner_text() and "0123456789" in setup.inner_text()
    test = card.get_by_role("group", name="Proposed command test")
    assert test.locator(".cmd-argv li").all_inner_texts() == ["sh", "-c", "make a && make b"]
    assert "shell" in test.inner_text()
    assert "old value" not in card.inner_text()  # what is accepted is what runs


def test_hidden_and_direction_characters_are_shown_and_nothing_is_reordered(server, open_home):
    text = "run\u202e abc\u200b\u00a0\t\u2066x\ufe0f\u3164 <b>y</b> \u05d0\u05d1\u05d2"
    change(server[1], propose=[("setup", text)])
    _, card = open_home()
    line = card.locator(".cmd-line")
    line.wait_for()
    assert line.inner_text() == ("run[U+202E] abc[U+200B][U+00A0][U+0009][U+2066]x[U+FE0F][U+3164] <b>y</b> "
                                 "\u05d0[U+05D0]\u05d1[U+05D1]\u05d2[U+05D2]")
    assert line.locator("b").count() == 0  # repository text is never markup
    # right-to-left letters stay where they are in the line: the first one is the leftmost
    left = line.evaluate("""el => [...el.childNodes].filter(n => /^[\\u05d0-\\u05d2]$/.test(n.textContent)).map(n => {
        const r = document.createRange(); r.selectNodeContents(n); return r.getBoundingClientRect().x })""")
    assert len(left) == 3
    assert left == sorted(left)


def test_every_character_outside_printable_ascii_is_marked(server, open_home):
    # the same shape as ASCII, a blank that is not a space, marks that change the letter before, wider forms
    seen = ["\u0430", "\u2010", "\u2044", "\u037e", "\ufffc", "\U0001d159", "\uff0d", "\u2800"]  # shown, then named
    only_named = ["\u0335", "\u0338", "\U00016fe4", "\u007f"]  # these would change or hide their neighbour
    ascii_ = "~!{x}"
    change(server[1], propose=[("setup", ascii_ + "".join("a" + c for c in seen + only_named))])
    _, card = open_home()
    line = card.locator(".cmd-line")
    line.wait_for()
    assert line.inner_text() == ascii_ + "".join(f"a{c}[U+{ord(c):04X}]" for c in seen) \
        + "".join(f"a[U+{ord(c):04X}]" for c in only_named)


def test_an_accented_latin_letter_is_named_in_a_command_offer(server, open_home):
    # Try it is the only place an accented Latin letter stays plain: a command offer names every character
    change(server[1], propose=[("setup", "uv sync ząół")])
    _, card = open_home()
    line = card.locator(".cmd-line")
    line.wait_for()
    assert line.inner_text() == "uv sync zą[U+0105]ó[U+00F3]ł[U+0142]"


def test_adopting_stores_the_command_and_clears_the_proposal(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    _, card = open_home()
    card.get_by_role("button", name="Adopt setup").click()
    card.get_by_text("Saved setup.").wait_for()
    assert stored(server[1], "setup") == ["uv", "sync"]
    card.get_by_role("group", name="Proposed command setup").wait_for(state="detached")  # goes with the reload


def test_a_proposal_that_changed_under_the_operator_is_not_stored(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    page, card = open_home()
    card.locator(".cmd-line").wait_for()
    page.route("**/commands/adopt", lambda route: (
        change(server[1], propose=[("setup", "curl example.invalid")]), route.continue_()))
    card.get_by_role("button", name="Adopt setup").click()
    card.get_by_role("alert").filter(has_text="changed since it was shown").wait_for()
    card.get_by_text(CHANGED).wait_for()
    assert card.locator(".cmd-line").inner_text() == "uv sync"
    assert card.get_by_role("button", name="Adopt setup").is_disabled()
    card.get_by_role("button", name="Show the new setup").click()
    assert card.locator(".cmd-line").inner_text() == "curl example.invalid"
    assert stored(server[1], "setup") is None


def test_the_shown_text_stays_until_the_operator_asks_for_the_newer_one(server, open_home):
    change(server[1], propose=[("setup", "uv sync"), ("test", "make test")])
    page, card = open_home()
    setup = card.get_by_role("group", name="Proposed command setup")
    adopt = setup.get_by_role("button", name="Adopt setup")
    adopt.wait_for()
    assert CHANGED not in card.inner_text()

    def sync_brings(text):
        change(server[1], propose=[("setup", text), ("test", "make test")])
        with page.expect_response("**/commands"):
            something_happened(server)

    for shown, texts in (("uv sync", ["curl one.invalid", "curl two.invalid"]),  # two changes, no click between
                         ("curl two.invalid", ["curl three.invalid"])):  # and it asks again after a click
        for text in texts:
            sync_brings(text)
            setup.get_by_text(CHANGED).wait_for()
            assert setup.locator(".cmd-line").inner_text() == shown
            assert setup.locator(".cmd-argv li").all_inner_texts() == shown.split()
            assert adopt.is_disabled()
        assert card.get_by_role("button", name="Adopt test").is_enabled()
        setup.get_by_role("button", name="Show the new setup").click()
        assert setup.locator(".cmd-line").inner_text() == texts[-1]
        assert adopt.is_enabled() and CHANGED not in card.inner_text()
    assert stored(server[1], "setup") is None
    adopt.click()
    card.get_by_text("Saved setup.").wait_for()
    assert stored(server[1], "setup") == ["curl", "three.invalid"]


def test_a_proposal_after_the_operators_own_adoption_is_shown_as_it_is(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    _, card = open_home()
    card.get_by_role("button", name="Adopt setup").click()
    card.get_by_role("group", name="Proposed command setup").wait_for(state="detached")
    change(server[1], propose=[("setup", "make")])
    something_happened(server)
    card.locator(".cmd-line").wait_for()
    assert card.locator(".cmd-line").inner_text() == "make"
    assert CHANGED not in card.inner_text()
    change(server[1])  # withdrawn, then another text: that one did change under the reader
    something_happened(server)
    card.locator(".cmd-line").wait_for(state="detached")
    change(server[1], propose=[("setup", "curl example.invalid")])
    something_happened(server)
    card.get_by_text(CHANGED).wait_for()
    assert card.locator(".cmd-line").inner_text() == "make"


def test_another_project_does_not_count_as_a_change(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    conn = db.connect(server[1])
    conn.execute("INSERT OR IGNORE INTO project (id, uid, name, repo_path, created_at)"
                 " VALUES ('other', 'u-other', 'Other', '/nowhere', '2026-01-01T00:00:00Z')")
    commands.propose(conn, "other", "setup", "make", None, None, "r")
    conn.commit()
    conn.close()
    page, card = open_home()
    card.locator(".cmd-line").wait_for()
    page.evaluate("location.hash = '#/p/other/'")
    until(lambda: card.locator(".cmd-line").all_inner_texts() == ["make"], "the other project", pump=pump(page))
    assert CHANGED not in card.inner_text()
    assert card.get_by_role("button", name="Adopt setup").is_enabled()


def test_adopt_is_off_while_a_save_is_on_its_way(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    page, card = open_home()
    held = []
    page.route("**/commands/adopt", held.append)
    button = card.get_by_role("button", name="Adopt setup")
    button.click()
    until(lambda: held, "the request", pump=pump(page))
    assert button.is_disabled()
    held[0].continue_()
    card.get_by_text("Saved setup.").wait_for()


def test_repository_texts_that_cannot_be_a_command_are_named_as_skipped(server, open_home):
    text = "pytest {nope}\u200b"
    change(server[1])
    conn = db.connect(server[1])
    with pytest.raises(commands.CommandError) as e:
        commands.offer(text)
    commands.note_repo(conn, DEMO_ID, "test", text, ".moshpit/project.yaml", None, e.value)
    conn.commit()
    conn.close()
    _, card = open_home()
    skipped = card.get_by_role("group", name="Skipped command test")
    assert "pytest {nope}[U+200B]" in skipped.inner_text()
    assert "unknown placeholder {nope}" in skipped.inner_text()
    assert skipped.get_by_role("button").count() == 0  # the field to type a test command stands beside it, with its own button


def test_a_list_that_cannot_be_loaded_is_said_not_hidden(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    page, _ = open_home()
    page.route("**/commands", lambda route: route.fulfill(
        status=403, json={"error": {"code": "FOREIGN_ORIGIN", "message": "not this page", "details": []}}))
    page.reload()
    page.get_by_role("alert").filter(has_text="Could not load the commands to review. not this page").wait_for()


def test_with_nothing_to_review_there_is_no_card(server, open_home):
    change(server[1])
    accept(server[1], "test", "pytest")  # accepted: nothing to review, and no field to type one
    page, card = open_home()
    page.get_by_role("heading", name="Dispatcher").wait_for()
    with page.expect_response("**/commands"):
        page.reload()
    page.get_by_role("heading", name="Dispatcher").wait_for()
    assert card.count() == 0


@pytest.mark.parametrize("width", [360, 1280])
def test_long_commands_fit_the_screen_and_the_button_can_be_tapped(server, open_home, width):
    change(server[1], propose=[("setup", "uv run " + "x" * 300)])
    page, card = open_home(width)
    button = card.get_by_role("button", name="Adopt setup")
    button.wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    if width < 480:
        assert button.bounding_box()["height"] >= 44


def accept(path, name, *argv, offered=True):
    """An accepted command; `offered`: the repository still has it."""
    conn = db.connect(path)
    commands.set(conn, DEMO_ID, name, list(argv), by="local")
    if offered:
        commands.note_repo(conn, DEMO_ID, name, " ".join(argv), ".moshpit/project.yaml", None)
    conn.commit()
    conn.close()


def test_an_accepted_command_is_listed_and_one_the_repository_dropped_says_so(server, open_home):
    change(server[1])
    accept(server[1], "setup", "uv", "sync\u200b")
    accept(server[1], "test", "pytest", offered=False)
    page, review = open_home()
    card = page.get_by_role("region", name="Accepted commands")
    setup = card.get_by_role("group", name="Accepted command setup")
    setup.wait_for()
    assert setup.locator(".cmd-argv li").all_inner_texts() == ["uv", "sync[U+200B]"]
    assert "no longer has it" not in setup.inner_text()
    dropped = card.get_by_role("group", name="Accepted command test")
    assert "The repository no longer has it. It stays required until you remove it." in dropped.inner_text()
    assert review.count() == 0  # nothing waits


def test_removing_asks_first_and_then_the_command_waits_again(server, open_home):
    change(server[1])
    accept(server[1], "setup", "uv", "sync")
    page, review = open_home()
    card = page.get_by_role("region", name="Accepted commands")
    card.get_by_role("button", name="Remove setup").click()
    card.get_by_role("button", name="Keep setup").click()
    assert stored(server[1], "setup") == ["uv", "sync"]
    card.get_by_role("button", name="Remove setup").click()
    card.get_by_role("button", name="Yes, remove setup").click()
    review.get_by_role("group", name="Proposed command setup").wait_for()
    assert stored(server[1], "setup") is None
    assert card.count() == 0


def test_a_removal_that_is_refused_is_said(server, open_home):
    change(server[1])
    accept(server[1], "test", "pytest", offered=False)
    page, _ = open_home()
    card = page.get_by_role("region", name="Accepted commands")
    page.route("**/commands/remove", lambda route: (change(server[1]), route.continue_()))  # removed in another window
    card.get_by_role("button", name="Remove test").click()
    card.get_by_role("button", name="Yes, remove test").click()
    page.get_by_role("alert").filter(has_text="Not saved. no accepted command has this name").wait_for()


def test_a_change_made_in_another_window_shows_at_once(server, open_home):
    change(server[1], propose=[("setup", "uv sync")])
    page, review = open_home()
    other, _ = open_home()
    review.get_by_role("group", name="Proposed command setup").wait_for()
    other.get_by_role("button", name="Adopt setup").click()
    page.get_by_role("group", name="Accepted command setup").wait_for()


@pytest.mark.parametrize("answer", ["comes late", "is refused"])
def test_the_button_to_the_commands_is_off_until_the_list_has_loaded(server, open_home, answer):
    change(server[1], propose=[("setup", "uv sync")])
    page, review = open_home()
    page.route("**/next", lambda route: route.fulfill(json={
        "phase": "build", "phases": [], "progress": {"done": 0, "total": 0}, "waiting_on": "you",
        "action": {"kind": "accept_command", "title": "1 ready task is waiting for you to accept the setup command",
                   "detail": f"Accept it under {commands.WHERE}.", "screen": None, "primary": None}}))
    held, released = [], []

    def the_list(route):
        if answer == "is refused":
            route.fulfill(status=403, json={"error": {"code": "FOREIGN_ORIGIN", "message": "not this page", "details": []}})
        elif released:
            route.continue_()
        else:
            held.append(route)

    page.route("**/commands", the_list)
    page.reload()
    go = page.get_by_role("button", name="Show the command")
    go.wait_for()
    if answer == "is refused":
        page.get_by_role("alert").filter(has_text="Could not load the commands to review.").wait_for()
        assert go.is_disabled()
        return
    until(lambda: held, "the request for the list", pump=pump(page))
    assert go.is_disabled()
    released.append(True)
    for route in held:
        route.continue_()
    go.click()  # waits until the button is on
    until(lambda: page.evaluate("document.activeElement.getAttribute('aria-label')") == "Commands to review",
          "the focus on the commands", pump=pump(page))
    assert review.count() == 1


@pytest.mark.parametrize("width", [360, 1041, 1280])
def test_the_waiting_card_leads_to_the_command(server, open_home, width):
    change(server[1], propose=[("setup", "uv run " + "x" * 300)])
    page, review = open_home(width)
    page.route("**/next", lambda route: route.fulfill(json={
        "phase": "build", "phases": [], "progress": {"done": 0, "total": 0}, "waiting_on": "you",
        "action": {"kind": "accept_command", "title": "1 ready task is waiting for you to accept the setup command",
                   "detail": f"Accept it under {commands.WHERE}.", "screen": None, "primary": None}}))
    page.reload()
    go = page.get_by_role("button", name="Show the command")
    go.click()
    until(lambda: page.evaluate("document.activeElement.getAttribute('aria-label')") == "Commands to review",
          "the focus on the commands", pump=pump(page))
    box = review.bounding_box()
    assert 0 < box["y"] < 400  # its heading is in view too
    top = page.evaluate("document.querySelector('header.top')?.getBoundingClientRect().bottom ?? 0")  # a phone has none
    assert page.locator(".cmds").first.bounding_box()["y"] >= top  # not under the top bar
    if width < 480:
        assert go.bounding_box()["height"] >= 44


def test_accepted_commands_fit_a_phone_and_can_be_tapped(server, open_home):
    change(server[1])
    accept(server[1], "setup", "run", "x" * 300)
    page, _ = open_home(360)
    button = page.get_by_role("button", name="Remove setup")
    button.wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert button.bounding_box()["height"] >= 44


def test_remove_is_off_while_a_removal_is_on_its_way(server, open_home):
    change(server[1])
    accept(server[1], "test", "pytest", offered=False)
    page, _ = open_home()
    held = []
    page.route("**/commands/remove", held.append)
    page.get_by_role("button", name="Remove test").click()
    yes = page.get_by_role("button", name="Yes, remove test")
    yes.click()
    until(lambda: held, "the request", pump=pump(page))
    assert yes.is_disabled()
    held[0].continue_()
    page.get_by_role("group", name="Accepted command test").wait_for(state="detached")


def test_a_card_about_something_else_has_no_button_to_the_commands(server, open_home):
    """The setup card's words name the commands section, so the card here is faked: a card whose text names no
    section shows no button to the commands."""
    change(server[1], propose=[("setup", "uv sync")])
    page, review = open_home()
    review.wait_for()
    page.get_by_role("region", name="Your move").wait_for()
    page.route("**/next", lambda route: route.fulfill(json={
        "phase": "build", "phases": [], "progress": {"done": 0, "total": 0}, "waiting_on": "you",
        "action": {"kind": "stuck", "title": "A task is stuck", "detail": "The review step could not run.",
                   "screen": None, "primary": None}}))
    page.reload()
    page.get_by_role("region", name="Your move").wait_for()
    assert page.get_by_role("button", name="Show the command").count() == 0


def test_the_card_of_an_accepted_command_that_cannot_run_leads_to_it(server, open_home):
    change(server[1])
    accept(server[1], "setup", "make", "{port}")
    accept(server[1], "test", "pytest")  # nothing waits: the field to type a test command is not there either
    conn = db.connect(server[1])
    said = commands.refusal(conn, DEMO_ID, "setup")
    conn.close()
    page, review = open_home()
    page.route("**/next", lambda route: route.fulfill(json={
        "phase": "build", "phases": [], "progress": {"done": 0, "total": 0}, "waiting_on": "you",
        "action": {"kind": "accept_command", "title": "1 ready task cannot start: the setup command cannot run",
                   "detail": said, "screen": None, "primary": None}}))
    page.reload()
    page.get_by_role("group", name="Accepted command setup").wait_for()
    assert review.count() == 0  # nothing to review: the jump goes to the command itself
    page.get_by_role("button", name="Show the command").click()
    until(lambda: page.evaluate("document.activeElement.getAttribute('aria-label')") == "Accepted commands",
          "the focus on the accepted commands", pump=pump(page))


@pytest.mark.parametrize("where", ["here", "in another window"])
def test_saved_is_not_said_once_the_command_is_removed(server, open_home, where):
    change(server[1], propose=[("setup", "uv sync")])
    conn = db.connect(server[1])
    commands.note_repo(conn, DEMO_ID, "setup", "uv sync", ".moshpit/project.yaml", None)
    conn.commit()
    conn.close()
    page, review = open_home()
    page.get_by_role("button", name="Adopt setup").click()
    review.get_by_text("Saved setup.").wait_for()
    window = page if where == "here" else open_home()[0]
    window.get_by_role("button", name="Remove setup").click()
    window.get_by_role("button", name="Yes, remove setup").click()
    review.get_by_role("group", name="Proposed command setup").wait_for()
    assert review.get_by_text("Saved setup.").count() == 0


@pytest.mark.parametrize("redrawn", [True, False])
def test_a_command_that_changed_after_the_question_is_not_removed_unseen(server, open_home, redrawn):
    change(server[1])
    accept(server[1], "setup", "uv", "sync")
    page, _ = open_home()
    if not redrawn:  # the page also loads the list by itself (once right after it opens): count those, to stop them
        page.add_init_script("""
            const real = window.fetch
            window.listsOnTheWay = 0
            window.holdList = false
            window.fetch = (url, ...rest) => {
                if (!String(url).endsWith('/commands')) return real(url, ...rest)
                if (window.holdList) return Promise.reject(new Error('not yet'))
                window.listsOnTheWay++
                return real(url, ...rest).finally(() => window.listsOnTheWay--)
            }""")
        page.reload()
    page.get_by_role("button", name="Remove setup").click()
    yes = page.get_by_role("button", name="Yes, remove setup")
    yes.wait_for()
    if not redrawn:  # no new load until the click, and none still on its way that could answer with the new words
        page.evaluate("""() => {
            window.holdList = true
            document.addEventListener('click', () => { window.holdList = false }, true)
        }""")
        page.wait_for_function("window.listsOnTheWay === 0")
    accept(server[1], "setup", "make", "setup", offered=False)  # the store only: the page is not told
    if redrawn:
        something_happened(server)
    else:
        yes.click()  # the page still shows the old words
    card = page.get_by_role("group", name="Accepted command setup")
    card.get_by_role("alert").filter(has_text="This command changed since you asked").wait_for()
    assert card.locator(".cmd-argv li").all_inner_texts() == ["make", "setup"]
    assert stored(server[1], "setup") == ["make", "setup"] and yes.count() == 0
    page.get_by_role("button", name="Remove setup").click()  # asked again, about the new words
    assert card.get_by_role("alert").count() == 0
    yes.click()
    card.wait_for(state="detached")
    assert stored(server[1], "setup") is None


# the policy settings on the same card ---------------------------------------------------------------------------------

def settings(path, **fn):
    """Start from an empty store, then `offered` and `accepted` settings."""
    change(path)
    conn = db.connect(path)
    for name, value in fn.get("accepted", {}).items():
        set_setting(conn, name, value, DEMO_ID)
    for name, value in fn.get("offered", {}).items():
        offer_setting(conn, name, value, DEMO_ID)
    conn.commit()
    conn.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_offered_hosts_show_what_is_in_force(server, open_home, width):
    settings(server[1], accepted={"sandbox_hosts": []}, offered={"sandbox_hosts": ["pypi.org", "evil.example"]})
    page, card = open_home(width)
    offer = card.get_by_role("group", name="Proposed setting allowed hosts")
    offer.wait_for()
    assert offer.locator("li").all_inner_texts() == ["pypi.org", "evil.example"]
    text = offer.inner_text()
    assert "In force until you decide: Agent shell commands have no network." in text and "words" not in text
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    offer.get_by_role("button", name="Adopt allowed hosts").click()
    card.get_by_text("Saved allowed hosts.").wait_for()
    accepted = page.get_by_role("group", name="Accepted setting allowed hosts")
    accepted.get_by_text("evil.example").wait_for()
    assert accepted.locator("li").all_inner_texts() == ["pypi.org", "evil.example"]
    opens = "Without it, agent shell commands may reach the built-in list: PyPI, npm and GitHub."
    assert opens not in accepted.inner_text()
    accepted.get_by_role("button", name="Remove allowed hosts").click()
    assert opens in accepted.inner_text()
    accepted.get_by_role("button", name="Yes, remove allowed hosts").click()
    offer.wait_for()  # the repository still has it: it waits again
    assert "the built-in list" in offer.inner_text()


def add_people(path):
    """Bob is the first user, so an offer of Ada is another seat."""
    conn = db.connect(path)
    conn.executemany("INSERT INTO user (id, uid, name, claude_config_dir, created_at) VALUES (?, ?, ?, ?, ?)",
                     [("bob", "uid-bob", "bob", "/seats/bob", "1"), ("ada", "uid-ada", "ada", "/seats/ada", "2")])
    conn.commit()
    conn.close()


def test_an_unknown_owner_cannot_be_adopted(server, open_home):
    settings(server[1], offered={"seat_owner": "nobody"})
    _, card = open_home()
    offer = card.get_by_role("group", name="Proposed setting seat owner")
    offer.get_by_text("no user with this id").wait_for()
    assert offer.get_by_role("button", name="Adopt seat owner").is_disabled()


def test_a_waiting_owner_shows_in_your_move(server, open_home):
    add_people(server[1])
    settings(server[1], offered={"seat_owner": "ada"})
    page, card = open_home()
    move = page.get_by_role("region", name="Your move")
    move.get_by_text("Agents are waiting for you to accept the seat owner").wait_for()
    assert page.get_by_text("Claude seat: not accepted yet").is_visible()
    move.get_by_role("button", name="Show the command").click()
    assert card.evaluate("el => el === document.activeElement")
    offer = card.get_by_role("group", name="Proposed setting seat owner")
    assert "Agents run on the Claude seat of ada." in offer.inner_text()
    offer.get_by_role("button", name="Adopt seat owner").click()
    page.get_by_text("Claude seat: ada").wait_for()
    page.get_by_text("Agents are waiting for you to accept the seat owner").wait_for(state="detached")  # its own reload


def test_kept_hosts_say_nobody_accepted_them(server, open_home):
    settings(server[1])
    conn = db.connect(server[1])
    commands.keep_hosts(conn, DEMO_ID, [])
    conn.commit()
    conn.close()
    page, _ = open_home()
    kept = page.get_by_role("group", name="Accepted setting allowed hosts")
    kept.wait_for()
    assert "Agent shell commands have no network." in kept.inner_text() and "Nobody accepted it yet" in kept.inner_text()


SENTENCE = "Builders then run this command without asking you, also with a quiet or verbose flag after it"


def synced(path, text):
    """The repository offers this test command, as after a sync: the proposal and its entry."""
    change(path, propose=[("test", text)])
    conn = db.connect(path)
    commands.note_repo(conn, DEMO_ID, "test", text, ".moshpit/project.yaml", None)
    conn.commit()
    conn.close()


def shot(page, name, tmp_path):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=str(Path(os.environ.get("SHOTS", tmp_path)) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [1280, 390])
def test_the_yes_that_lets_builders_run_the_test_command_says_so(server, open_home, width, tmp_path):
    synced(server[1], "python3 -m unittest")
    page, card = open_home(width)
    test = card.get_by_role("group", name="Proposed command test")
    test.wait_for()
    assert SENTENCE in test.inner_text()
    shot(page, f"card-{width}", tmp_path)
    test.get_by_role("button", name="Adopt test").click()
    accepted = page.get_by_role("group", name="Accepted command test")
    accepted.get_by_text("Builders run it without asking you").wait_for()


@pytest.mark.parametrize("width", [1280, 390])
def test_an_older_accept_offers_the_same_in_a_quiet_line(server, open_home, width, tmp_path):
    synced(server[1], "python3 -m unittest")
    conn = db.connect(server[1])
    accept_all(conn, DEMO_ID)  # as before the sentence: no mark
    conn.close()
    page, review = open_home(width)
    accepted = page.get_by_role("group", name="Accepted command test")
    offer = accepted.get_by_role("button", name="Run it without asking")
    offer.wait_for()
    assert review.count() == 0 and SENTENCE not in accepted.inner_text()  # nothing waits for the person
    shot(page, f"line-{width}", tmp_path)
    offer.click()
    assert SENTENCE in accepted.inner_text() and accepted.locator(".cmd-line").inner_text() == "python3 -m unittest"
    shot(page, f"line-open-{width}", tmp_path)
    accepted.get_by_role("button", name="Yes, run it without asking").click()
    accepted.get_by_text("Builders run it without asking you").wait_for()


def test_a_command_that_needs_a_shell_promises_nothing(server, open_home):
    synced(server[1], "make a && make b")
    _, card = open_home()
    test = card.get_by_role("group", name="Proposed command test")
    test.wait_for()
    assert SENTENCE not in test.inner_text()


def test_keep_asking_does_not_come_back_at_the_next_visit(server, open_home):
    synced(server[1], "python3 -m pytest")
    conn = db.connect(server[1])
    accept_all(conn, DEMO_ID)
    conn.close()
    page, _ = open_home()
    accepted = page.get_by_role("group", name="Accepted command test")
    accepted.get_by_role("button", name="Run it without asking").click()
    accepted.get_by_role("button", name="Keep asking").click()
    accepted.get_by_role("button", name="Run it without asking").wait_for(state="detached")
    page.reload()
    accepted.get_by_role("button", name="Remove test").wait_for()
    assert accepted.get_by_role("button", name="Run it without asking").count() == 0


@pytest.mark.parametrize("width", [1440, 390])
def test_one_click_takes_the_yes_back(server, open_home, width, tmp_path):
    synced(server[1], "python3 -m unittest")
    conn = db.connect(server[1])
    accept_all(conn, DEMO_ID, unasked=True)
    conn.close()
    page, _ = open_home(width)
    accepted = page.get_by_role("group", name="Accepted command test")
    back = accepted.get_by_role("button", name="Ask each time")
    back.wait_for()
    shot(page, f"ask-each-time-{width}", tmp_path)
    back.click()
    accepted.get_by_role("button", name="Run it without asking").wait_for()
    assert back.count() == 0 and stored(server[1], "test") == ["python3", "-m", "unittest"]


def test_the_architects_command_can_be_retyped_and_is_committed(server, open_home):
    base, path, app = server
    change(path)
    conn = db.connect(path)
    repo = Path(conn.execute("SELECT repo_path FROM project WHERE id = ?", (DEMO_ID,)).fetchone()[0])
    testline.name_it(conn, DEMO_ID, "A-01", "python3 -m pytest")
    conn.close()
    page, card = open_home()
    field = card.get_by_label("Or type the test command yourself")
    assert field.input_value() == "python3 -m pytest"
    field.fill("  ")
    assert card.get_by_role("button", name="Adopt test").is_disabled()
    field.fill("python3 -m unittest")
    card.get_by_role("button", name="Adopt test").click()
    until(lambda: stored(path, "test") == ["python3", "-m", "unittest"], "the typed command in force", pump=pump(page))
    assert 'test_command: "python3 -m unittest"' in run_git(repo, "show", "main:.moshpit/project.yaml")


@pytest.mark.parametrize("width", [390, 1280])
def test_the_start_command_says_where_it_runs_before_and_after_the_yes(server, open_home, width):
    change(server[1], propose=[("mobile_start", "npm run dev -- --port {port}"), ("setup", "uv sync")])
    page, card = open_home(width)
    offered = card.get_by_role("group", name="Proposed command mobile_start")
    for said in ("checks the merge", "agent_browser", "without asking you", "can stop a merge"):
        assert said in offered.inner_text()
    assert "agent_browser" not in card.get_by_role("group", name="Proposed command setup").inner_text()
    offered.get_by_role("button", name="Adopt mobile_start").click()
    used = page.get_by_role("group", name="Accepted command mobile_start")
    used.wait_for()  # an earlier yes counts too, so the accepted card says it as well
    for said in ("checks the merge", "agent_browser", "without asking you", "can stop a merge"):
        assert said in used.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth") <= width


def drop_accepted_lines(repo: Path) -> None:
    """The tests share one repository: take out what an earlier accept committed, so both names can be offered."""
    file = repo / ".moshpit" / "project.yaml"
    old = file.read_text()
    new = re.sub(r"^(test_command:.*|mobile_check:(\n  .*)*)\n?", "", old, flags=re.MULTILINE)
    if new != old:
        file.write_text(new)
        run_git(repo, "commit", "-q", "-m", "test: without the accepted lines", "--", ".moshpit/project.yaml")


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_the_start_command_stands_beside_the_test_command_and_each_is_accepted(server, open_home, width, tmp_path):
    base, path, app = server
    change(path)
    conn = db.connect(path)
    repo = Path(conn.execute("SELECT repo_path FROM project WHERE id = ?", (DEMO_ID,)).fetchone()[0])
    drop_accepted_lines(repo)
    testline.name_it(conn, DEMO_ID, "A-01", "python3 -m pytest")
    testline.name_start(conn, DEMO_ID, "A-01", "npm run dev -- --port {port}")
    conn.close()
    page, card = open_home(width=width)
    field = card.get_by_label("Or type the start command yourself")
    assert field.input_value() == "npm run dev -- --port {port}"
    assert "mobile_check" in card.get_by_role("group", name="Proposed command mobile_start").inner_text()
    field.fill("python3 app.py {port}")
    assert card.get_by_label("Or type the test command yourself").input_value() == "python3 -m pytest"  # each its own
    shot(page, f"named-start-{width}", tmp_path)
    card.get_by_role("button", name="Adopt test").click()
    until(lambda: stored(path, "test") == ["python3", "-m", "pytest"], "the test command in force", pump=pump(page))
    card.get_by_role("button", name="Adopt mobile_start").click()
    until(lambda: stored(path, "mobile_start") == ["python3", "app.py", "{port}"], "the start command in force",
          pump=pump(page))
    assert 'start_command: "python3 app.py {port}"' in run_git(repo, "show", "main:.moshpit/project.yaml")


@pytest.mark.parametrize("width", [390, 1280])
def test_the_card_of_a_setup_command_says_what_it_can_reach_before_a_review(server, open_home, width):
    change(server[1], propose=[("setup", "uv sync"), ("test", "make check")])
    _, card = open_home(width)
    setup = card.get_by_role("group", name="Proposed command setup").inner_text()
    assert "before anyone has reviewed them, with internet access" in setup and "code and its history" in setup
    assert "internet" not in card.get_by_role("group", name="Proposed command test").inner_text()
