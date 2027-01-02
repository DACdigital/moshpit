"""Decision cards in a real browser (PO inbox, pass card, spec review): a card whose call went through takes no second
one while its list reloads, and a refused call leaves its error on the card with the buttons usable once more.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import Held, close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
QUESTION = "Should the shop sell gift cards?"
PROPOSAL = "Cut the launch date"
Q_CARD = 'article[aria-label^="Question:"]'
P_CARD = 'article[aria-label^="Proposal:"]'
INBOX_URL = re.compile(r"/inbox$")
DECIDE_URL = re.compile(r"/approvals/[^/]+/decide$")
CALL_URL = re.compile(r"/approvals/[^/]+/(decide|reverse|take-over)$|/tasks/[^/]+/merge$")  # every call a pass card button sends
LIST_URL = {"approvals": re.compile(r"/approvals(\?[^/]*)?$"), "spec-review": re.compile(r"/spec-review$")}


@pytest.fixture
def serve(tmp_path):
    """serve() -> (base_url, db path, the question and the proposal). Every call is a new app and database.
    The port is bound once and the open socket goes to uvicorn, so no other process can take it in between."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    servers: list = []

    def make():
        tmp = tmp_path / f"s{len(servers)}"
        path = tmp / "m.db"
        seed_demo(path, tmp / "repo")
        conn = db.connect(path)
        conn.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")  # leave only our two cards
        conn.commit()
        question = approvals.raise_gate(conn, EventBus(), DEMO_ID, "question", f"Question: {QUESTION}",
                                        payload={"question": QUESTION, "options": ["Yes", "No"]}).approval
        proposal = approvals.raise_gate(conn, EventBus(), DEMO_ID, "proposal", f"Proposal: {PROPOSAL}",
                                        payload={"title": PROPOSAL, "kind": "change", "why": "One task too many.",
                                                 "changes": "Cut the launch date."}).approval
        conn.close()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True, kwargs={"sockets": [sock]})
        thread.start()
        until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
        servers.append((server, thread, sock))
        return base, path, {"question": question, "proposal": proposal}

    yield make
    for server, thread, sock in servers:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def loaded(page):
    """The inbox is on screen and settled: every list fetch the page makes while it opens is done — the shell badge
    and the screen each ask twice, on mount and 250 ms later when the live timer fires — and a card of both kinds
    is there. Waiting for all four keeps a late timer fetch from being held later as if it were the reload after a
    decision; then the first held list request can only be the one the card itself asks for once its call is done."""
    page.get_by_role("heading", name="PO inbox").wait_for()
    page.wait_for_function(
        "performance.getEntriesByType('resource').filter(e => /\\/inbox$/.test(e.name)).length >= 4")
    page.locator(Q_CARD).wait_for()
    page.locator(P_CARD).wait_for()


def row(path, aid):
    conn = db.connect(path)
    try:
        return approvals.get(conn, DEMO_ID, aid)
    finally:
        conn.close()


def answer_question(page):
    """Answer the one question card; the decide call goes through. Returns (card, the Answer button)."""
    card = page.locator(Q_CARD)
    card.get_by_role("textbox", name="Your answer").fill("Yes, from the shop page")
    button = card.get_by_role("button", name="Answer")
    button.click()
    return card, button


def reject_proposal(page):
    """Reject the one proposal card through its dialog; the decide call goes through. Returns (card, Approve, Reject).
    The Approve button is never clicked: an accepted proposal starts a lead run, and this test is about the guard."""
    card = page.locator(P_CARD)
    card.get_by_role("button", name="Reject").click()
    dlg = page.get_by_role("dialog", name="Reject this proposal")
    dlg.get_by_label("Note").fill("Not this quarter")
    dlg.get_by_role("button", name="Reject").click()
    return card, card.get_by_role("button", name="Approve"), card.get_by_role("button", name="Reject")


def hold_reload(page):
    """Keep every list request unanswered and count the decide calls. Returns (held, sent)."""
    held, sent = [], []
    page.route(INBOX_URL, lambda route: held.append(route))  # the reload after the decision never arrives
    page.on("request", lambda r: sent.append(r.url) if DECIDE_URL.search(r.url) else None)
    return held, sent


CASES = [  # id, which card is decided, viewport width
    ("question_desktop", "question", 1280),
    ("question_phone", "question", 390),
    ("proposal_desktop", "proposal", 1280),
    ("proposal_phone", "proposal", 390),
]


@pytest.mark.parametrize("card_kind,width", [(c[1], c[2]) for c in CASES], ids=[c[0] for c in CASES])
def test_a_decided_inbox_card_takes_no_second_call_while_the_list_reloads(browser, serve, card_kind, width):
    base_url, path, made = serve()
    page = browser.new_page(viewport={"width": width, "height": 844 if width < 500 else 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/inbox")
        loaded(page)
        held, sent = hold_reload(page)
        if card_kind == "question":
            card, first = answer_question(page)
            others = [card.get_by_role("button", name="Reject")]
        else:
            card, first, *others = reject_proposal(page)
        until(lambda: held, "the reload is on its way", pump=pump(page))
        # the decision went through and the list is still loading: no button of the card may fire again
        assert first.is_disabled()
        for other in others:
            assert other.is_disabled()
        first.click(force=True)  # a second click on a disabled button sends nothing
        assert len(sent) == 1
        got = row(path, made[card_kind]["id"])
        assert got["status"] == ("answered" if card_kind == "question" else "rejected")
    finally:
        close_page(page)


@pytest.mark.parametrize("card_kind", ["question", "proposal"], ids=["question", "proposal"])
def test_a_refused_inbox_call_shows_its_error_and_reenables_the_card(browser, serve, card_kind):
    base_url, path, made = serve()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/inbox")
        loaded(page)
        aid = made[card_kind]["id"]
        decided = "answered" if card_kind == "question" else "rejected"  # what a second decide meets on the server
        page.route(DECIDE_URL, lambda route: route.fulfill(
            status=409, headers={"content-type": "application/json"},
            body=f'{{"error": {{"code": "APPROVAL_NOT_OPEN", "message": "approval {aid} is {decided}, not open"}}}}'))
        sent = []
        page.on("request", lambda r: sent.append(r.url) if DECIDE_URL.search(r.url) else None)
        card = page.locator(Q_CARD if card_kind == "question" else P_CARD)
        primary = card.get_by_role("button", name="Answer" if card_kind == "question" else "Approve")
        if card_kind == "question":
            card.get_by_role("textbox", name="Your answer").fill("Yes, from the shop page")
            primary.click()
        else:  # the refused call never reaches the server: the Approve dialog is safe to drive here
            primary.click()
            page.get_by_role("dialog", name="Approve this proposal").get_by_role("button", name="Approve").click()
        alert = card.get_by_role("alert")
        alert.wait_for()
        assert "not open" in alert.inner_text()  # the server's reason for refusing a second decide
        reject = card.get_by_role("button", name="Reject")
        assert not primary.is_disabled() and not reject.is_disabled()  # the card works again
        # the same button sends a second call from here
        if card_kind == "question":
            primary.click()
        else:
            primary.click()
            page.get_by_role("dialog", name="Approve this proposal").get_by_role("button", name="Approve").click()
        until(lambda: len(sent) == 2, "the second call goes out", pump=pump(page))
        assert row(path, made[card_kind]["id"])["status"] == "open"  # nothing was decided
    finally:
        close_page(page)


def gate(path, kind, title, payload, mode=None):
    """Raise a gate next to the two inbox cards; `mode` "lead" leaves it with the lead agent."""
    conn = db.connect(path)
    try:
        made = approvals.raise_gate(conn, EventBus(), DEMO_ID, kind, title, payload=payload).approval
        if mode:
            conn.execute("UPDATE approval SET mode = ? WHERE id = ?", (mode, made["id"]))
            conn.commit()
        return made
    finally:
        conn.close()


def open_list(page, base_url, screen):
    """Open a screen and wait until both list fetches it makes while opening are done (see `loaded`)."""
    page.goto(f"{base_url}/#/p/{DEMO_ID}/{screen}")
    page.wait_for_function(
        f"performance.getEntriesByType('resource').filter(e => /\\/{screen}(\\?[^/]*)?$/.test(e.name)).length >= 2")


def hold_list(page, screen):
    """Keep every reload of the screen's list unanswered and count the calls. Returns (held, sent)."""
    held, sent = Held(page, LIST_URL[screen]), []
    page.on("request", lambda r: sent.append(r.url) if CALL_URL.search(r.url) else None)
    return held, sent


def pass_card(page, title):
    return page.get_by_role("article", name=re.compile(re.escape(title)))


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
def test_an_approved_pass_takes_no_second_call_while_the_list_reloads(browser, serve, width):
    base_url, path, _made = serve()
    made = gate(path, "risky", "Delete the old data", {"action": "delete"})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        open_list(page, base_url, "approvals")
        held, sent = hold_list(page, "approvals")
        card = pass_card(page, "Delete the old data")
        card.get_by_role("button", name="Approve").click()
        until(lambda: held, "the reload is on its way", pump=pump(page))
        for name in ("Approve", "Reject", "Withdraw"):
            assert card.get_by_role("button", name=name).is_disabled(), f"{name} can be clicked again"
        card.get_by_role("button", name="Approve").click(force=True)
        assert len(sent) == 1
        assert row(path, made["id"])["status"] == "approved"
    finally:
        close_page(page)


def test_a_reversed_decision_takes_no_second_call_while_the_list_reloads(browser, serve):
    base_url, path, _made = serve()
    made = gate(path, "risky", "Delete the old data", {"action": "delete"})
    conn = db.connect(path)
    conn.execute("UPDATE approval SET status = 'approved', decider_kind = 'lead' WHERE id = ?", (made["id"],))
    conn.commit()
    conn.close()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        open_list(page, base_url, "approvals")
        held, sent = hold_list(page, "approvals")
        reverse = pass_card(page, "Delete the old data").get_by_role("button", name="Reverse")
        reverse.click()
        page.get_by_role("dialog", name="Reverse this decision").get_by_role("button", name="Reverse").click()
        until(lambda: held, "the reload is on its way", pump=pump(page))
        assert reverse.is_disabled(), "Reverse can be clicked again"
        reverse.click(force=True)
        assert len(sent) == 1
    finally:
        close_page(page)


def test_a_retried_merge_can_be_retried_again_once_the_list_has_reloaded(browser, serve):
    base_url, path, _made = serve()
    made = gate(path, "merge", "Merge the gift cards", {})
    page = browser.new_page(viewport={"width": 1280, "height": 900})

    def still_to_merge(route):  # an approved merge that stays unmerged, whatever is retried
        body = route.fetch().json()
        for item in body["items"]:
            if item["id"] == made["id"]:
                item.update(status="approved", merge_retry=True, task_id="T-1")
        route.fulfill(json=body)

    try:
        page.route(LIST_URL["approvals"], still_to_merge)
        page.route(re.compile(r"/tasks/T-1/merge$"), lambda route: route.fulfill(json={}))
        open_list(page, base_url, "approvals")
        held, sent = hold_list(page, "approvals")
        retry = pass_card(page, "Merge the gift cards").get_by_role("button", name="Retry merge")
        retry.click()
        until(lambda: held, "the reload is on its way", pump=pump(page))
        assert retry.is_disabled(), "Retry merge can be clicked again"
        retry.click(force=True)
        assert len(sent) == 1
        still_to_merge(held.pop(0))  # the reload lands with the merge still open
        until(retry.is_enabled, "Retry merge works again", pump=pump(page))
    finally:
        close_page(page)


def test_a_pass_taken_over_is_usable_once_the_list_has_reloaded(browser, serve):
    base_url, path, _made = serve()
    made = gate(path, "risky", "Delete the old data", {"action": "delete"}, mode="lead")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        with page.expect_response(re.compile(r"/events$")):  # the live stream is on before the click
            open_list(page, base_url, "approvals")
        held, sent = hold_list(page, "approvals")
        card = pass_card(page, "Delete the old data")
        take = card.get_by_role("button", name="Take over")
        take.click()
        # Two asks: the card's reload and the one the take-over's live event brings. The screen reads the newer only.
        until(lambda: len(held) >= 2, "the list is asked for twice", pump=pump(page))
        assert take.is_disabled(), "Take over can be clicked again"
        held.release()
        approve = card.get_by_role("button", name="Approve")
        approve.click()  # the same card, now the person's to decide
        until(lambda: len(sent) == 2, "the decision goes out", pump=pump(page))
        until(lambda: row(path, made["id"])["status"] == "approved", "the pass is approved", pump=pump(page))
    finally:
        close_page(page)


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
def test_a_decided_spec_takes_no_second_call_while_the_list_reloads(browser, serve, width):
    base_url, path, _made = serve()
    made = gate(path, "spec", "Spec of the gift cards", {"item_id": "R-1"})
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        open_list(page, base_url, "spec-review")
        held, sent = hold_list(page, "spec-review")
        card = pass_card(page, "Spec of the gift cards")
        card.get_by_role("button", name="Ask for changes").click()
        dialog = page.get_by_role("dialog", name="What should change?")
        dialog.get_by_label("Note").fill("Not yet")
        dialog.get_by_role("button", name="Send").click()
        until(lambda: held, "the reload is on its way", pump=pump(page))
        for name in ("Approve", "Ask for changes"):
            assert card.get_by_role("button", name=name).is_disabled(), f"{name} can be clicked again"
        card.get_by_role("button", name="Approve").click(force=True)
        assert len(sent) == 1
        assert row(path, made["id"])["status"] == "rejected"
    finally:
        close_page(page)


@pytest.mark.parametrize("screen", ["approvals", "spec-review"], ids=["pass", "spec"])
def test_a_refused_call_leaves_the_pass_and_the_spec_usable(browser, serve, screen):
    base_url, path, _made = serve()
    kind = "spec" if screen == "spec-review" else "risky"
    gate(path, kind, "A gate to refuse", {"item_id": "R-1"} if kind == "spec" else {"action": "delete"})
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        open_list(page, base_url, screen)
        page.route(DECIDE_URL, lambda route: route.fulfill(
            status=409, headers={"content-type": "application/json"},
            body='{"error": {"code": "APPROVAL_NOT_OPEN", "message": "not open"}}'))
        card = pass_card(page, "A gate to refuse")
        approve = card.get_by_role("button", name="Approve")
        approve.click()
        card.get_by_role("alert").wait_for()
        no = "Ask for changes" if kind == "spec" else "Reject"
        assert not approve.is_disabled() and not card.get_by_role("button", name=no).is_disabled()
    finally:
        close_page(page)


def test_a_list_reload_during_the_call_does_not_free_the_pass(browser, serve):
    base_url, path, _made = serve()
    gate(path, "risky", "Delete the old data", {"action": "delete"})
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        stream, calls, held = [], [], []
        page.route("**/events*", stream.append)
        open_list(page, base_url, "approvals")
        page.route(DECIDE_URL, lambda route: calls.append(route))
        approve = pass_card(page, "Delete the old data").get_by_role("button", name="Approve")
        approve.click()
        until(lambda: calls and stream, "the call and the live stream are held", pump=pump(page))
        frame = f'event: approval\ndata: {{"kind": "approval", "project_id": "{DEMO_ID}"}}\n\n'
        with page.expect_response(LIST_URL["approvals"]) as fresh:
            stream.pop(0).fulfill(status=200, content_type="text/event-stream", body=frame)
        fresh.value.finished()
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        page.route(LIST_URL["approvals"], lambda route: held.append(route))
        calls.pop(0).continue_()
        until(lambda: held, "the reload after the call is on its way", pump=pump(page))
        assert approve.is_disabled(), "Approve can be clicked again"
    finally:
        close_page(page)
