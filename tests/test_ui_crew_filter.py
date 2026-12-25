"""The Crew page filters the crew by state: a count on every state, and only the cards of that state.

The states are the ones a crew card already shows: an agent that runs is Running, one that waits for an approval is
Waiting, one that never ran is Idle. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and
installs chromium)."""

import json
import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1440, "height": 900}
CREW = f"/p/{DEMO_ID}/crew"
CARDS = ".crewgrid .card"
STATES = ("All", "Running", "Waiting", "Queued", "Paused", "Done", "Failed", "Idle")

# Agent -> (status, step) in the database. Every other agent of the template stays idle: status 'done', never started.
LIVE = {
    "A-01": ("running", "writing the tests"),
    "A-02": ("starting", "queued"),
    "A-03": ("waiting", "waiting for the lead"),
    "A-04": ("paused", None),
    "A-05": ("stopped", None),
    "A-06": ("done", None),
    "A-07": ("failed", "the run crashed"),
    "A-08": ("stuck", "needs help"),
    "A-09": ("waiting", "idle"),
}
# The filter state each database status belongs to: an agent that is starting is on its way, one that is stopped is
# paused, and a stuck or a failed run needs help, so both are Failed. An agent that only has a place in the queue is
# Queued, and one whose run waits for a message is Idle.
BUCKET = {"running": "Running", "starting": "Running", "waiting": "Waiting", "paused": "Paused", "stopped": "Paused",
          "done": "Done", "failed": "Failed", "stuck": "Failed"}
OTHER = {("starting", "queued"): "Queued", ("waiting", "idle"): "Idle"}
# What the header and the home card say for LIVE: the same numbers as the tabs. Idle is A-09 and the seven agents that
# never ran.
WORDS = "1 running, 1 waiting, 2 paused, 8 idle, 1 queued"


def _serve(tmp_path, states, retired=False):
    """Seed the demo project and serve the built UI. Yields (base_url, expected): expected maps a filter state to the
    stage names the cards of that state show.

    Every agent of the crew gets the state of `states`, or idle when it is not in it. That is written after the server
    started, because at start the run manager puts every agent that is starting, running or waiting back to done or
    paused: no run of a previous process is alive any more. With `retired`, every agent is retired first: the crew page
    then has no crew at all."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    # A task left in building or review is work the server takes up again at boot: it starts a run for it, and the run
    # then writes the state of its agent. Nothing on the crew page shows a task, so here they are all done and the
    # server leaves the crew alone.
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        if retired:
            conn.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = ?", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    conn = db.connect(path)
    try:
        stage = {r["id"]: r["stage_name"] for r in
                 conn.execute("SELECT id, stage_name FROM agent WHERE project_id = ? AND def_status != 'retired'",
                              (DEMO_ID,))}
        for aid in stage:
            status, step = states.get(aid, ("done", None))
            conn.execute("UPDATE agent SET status = ?, step = ?, started_at = ? WHERE project_id = ? AND id = ?",
                         (status, step, db.now() if aid in states else None, DEMO_ID, aid))
        conn.commit()
    finally:
        conn.close()
    expected = {state: [] for state in STATES}
    expected["All"] = sorted(stage.values())
    expected["Idle"] = sorted(name for aid, name in stage.items() if aid not in states)
    for aid, name in stage.items():
        if aid in states:
            expected[OTHER.get(states[aid]) or BUCKET[states[aid][0]]].append(name)
    yield f"http://127.0.0.1:{port}", expected
    server.should_exit = True
    t.join(timeout=5)


@pytest.fixture
def crew_url(tmp_path):
    """The demo crew with agents in every state the filter offers."""
    yield from _serve(tmp_path, LIVE)


@pytest.fixture
def idle_url(tmp_path):
    """The demo crew as it is seeded: every agent idle, no run yet."""
    yield from _serve(tmp_path, {})


@pytest.fixture
def retired_url(tmp_path):
    """The demo project with every agent retired: no crew left to filter."""
    yield from _serve(tmp_path, LIVE, retired=True)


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


def open_crew(browser, base_url, viewport=DESKTOP):
    page = browser.new_page(viewport=viewport)
    page.goto(f"{base_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    return page


def pick(page, state, count):
    """Click the filter button of `state` and wait for the page to show that it is the selected one."""
    page.get_by_role("tab", name=re.compile(rf"^{state}\s+{count}$")).click()
    page.locator("[role=tab][aria-selected='true']", has_text=state).wait_for()


def names(page):
    """The stage names of the cards on the page, lower-cased: the card prints a name upper case, and what the filter
    decides is which agent is shown, not the case of its name."""
    return sorted(t.casefold() for t in page.locator(f"{CARDS} .nm").all_inner_texts())


def shown(of_them):
    """The stage names a state is expected to show, in the lower case `names` returns."""
    return sorted(n.casefold() for n in of_them)


def test_every_state_has_a_button_with_the_number_of_agents_in_it(browser, crew_url):
    base_url, expected = crew_url
    page = open_crew(browser, base_url)
    try:
        tabs = page.get_by_role("tab")
        labels = [tabs.nth(i).inner_text() for i in range(tabs.count())]
        for state in STATES:
            assert page.get_by_role("tab", name=re.compile(rf"^{state}\s+{len(expected[state])}$")).count() == 1, (state, labels)
    finally:
        page.close()


@pytest.mark.parametrize("state", STATES[1:])
def test_a_state_shows_only_the_agents_of_that_state(browser, crew_url, state):
    base_url, expected = crew_url
    page = open_crew(browser, base_url)
    try:
        pick(page, state, len(expected[state]))
        assert names(page) == shown(expected[state]), state
    finally:
        page.close()


def test_all_brings_the_whole_crew_back(browser, crew_url):
    base_url, expected = crew_url
    page = open_crew(browser, base_url)
    try:
        pick(page, "Running", len(expected["Running"]))
        assert len(names(page)) == len(expected["Running"])
        pick(page, "All", len(expected["All"]))
        assert names(page) == shown(expected["All"])
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_filter_works_at_phone_and_desktop_width(browser, crew_url, viewport):
    base_url, expected = crew_url
    page = open_crew(browser, base_url, viewport)
    try:
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert w[0] <= w[1], f"the crew page scrolls sideways: {w[0]} > {w[1]}"
        assert page.get_by_role("tab").count() == len(STATES)
        last = page.get_by_role("tab", name=re.compile(r"^Idle\s+\d+$"))
        last.scroll_into_view_if_needed()  # on a phone the row of states scrolls sideways inside itself
        last.click()
        page.locator("[role=tab][aria-selected='true']", has_text="Idle").wait_for()
        assert names(page) == shown(expected["Idle"])
        if viewport["width"] < 500:  # a thumb has to reach it
            box = last.bounding_box()
            assert box["height"] >= 44 and box["width"] >= 44, box
    finally:
        page.close()


def test_a_crew_with_no_live_agents_has_nothing_to_filter(browser, retired_url):
    base_url, _expected = retired_url
    page = browser.new_page(viewport=DESKTOP)  # no card to wait for: there is no crew
    page.goto(f"{base_url}/#{CREW}")
    try:
        page.get_by_text("No agents yet").wait_for()
        assert page.get_by_role("tab").count() == 0
        assert page.locator(CARDS).count() == 0
    finally:
        page.close()


def test_a_state_with_no_agents_says_so(browser, idle_url):
    base_url, expected = idle_url
    page = open_crew(browser, base_url)
    try:
        pick(page, "Running", len(expected["Running"]))
        page.get_by_text("No agents in this state").wait_for()
        assert page.locator(CARDS).count() == 0
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_header_and_the_home_card_say_what_the_cards_show(browser, crew_url, viewport):
    base_url, _ = crew_url
    page = open_crew(browser, base_url, viewport)
    try:
        page.locator(".chip", has_text=WORDS).wait_for()
        page.get_by_role("tab", name=re.compile(r"^Idle\s*8$", re.IGNORECASE)).wait_for()
        assert page.evaluate("innerWidth") == viewport["width"], "the words made the page wider than the screen"
        page.goto(f"{base_url}/#/")
        page.locator(".stats", has_text=WORDS).wait_for()
    finally:
        page.close()


APPROVAL = ("spec", "human", {})
ASKED = ("stuck", "human", {"question": "Which database?"})  # listed in Open questions, not on Approvals
ASKED_PO = ("question", "human", {"question": "Who signs?"})  # listed in the PO inbox
PROPOSAL = ("proposal", "human", {"title": "Drop the export"})
WAITING = [
    ((APPROVAL,), "1 approval waits for you"),
    ((ASKED,), "1 question waits for you"),
    ((PROPOSAL,), "1 proposal waits for you"),
    ((APPROVAL, APPROVAL, ASKED), "2 approvals and 1 question wait for you"),
    ((APPROVAL, ASKED, ASKED_PO, PROPOSAL), "1 approval, 2 questions and 1 proposal wait for you"),
    ((("spec", "lead", {}),), "nothing waits for you"),
]


def _set_waiting(path, waiting):
    """Leave exactly these approvals open."""
    conn = db.connect(path)
    try:
        conn.execute("UPDATE approval SET status = 'withdrawn'")
        rows = [r[0] for r in conn.execute("SELECT rowid FROM approval ORDER BY rowid")]
        columns = [c[1] for c in conn.execute("PRAGMA table_info(approval)")]
        picked = ", ".join("id || '-' || ?" if c in ("id", "uid") else c for c in columns)
        for n in range(len(waiting) - len(rows)):  # the demo has three: copy one for each more that a case needs
            added = conn.execute(f"INSERT INTO approval ({', '.join(columns)}) SELECT {picked} FROM approval WHERE rowid = ?",
                                 (*[n] * sum(c in ("id", "uid") for c in columns), rows[0]))
            rows.append(added.lastrowid)
        for rowid, (gate, mode, payload) in zip(rows, waiting, strict=False):
            conn.execute("UPDATE approval SET status = 'open', gate = ?, mode = ?, payload = ?, task_id = NULL"
                         " WHERE rowid = ?", (gate, mode, json.dumps(payload), rowid))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_home_card_names_what_waits_for_you(browser, crew_url, tmp_path, viewport):
    base_url, _ = crew_url
    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{base_url}/#/")
        for waiting, words in WAITING:
            _set_waiting(tmp_path / "m.db", waiting)
            page.reload()
            page.locator(".stats").get_by_text(re.compile(f"^\\s*{words}\\s*$", re.IGNORECASE)).wait_for()
            assert page.evaluate("innerWidth") == viewport["width"], "the words made the page wider than the screen"
        _set_waiting(tmp_path / "m.db", (APPROVAL, APPROVAL, ASKED))
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        page.get_by_role("heading", name=re.compile(r"^Waiting for you\s*2$", re.IGNORECASE)).wait_for()
        page.get_by_role("link", name=re.compile("^1 agent question waits")).wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_an_idle_card_says_when_its_agent_never_ran(browser, crew_url, viewport):
    base_url, expected = crew_url
    page = open_crew(browser, base_url, viewport)
    try:
        pick(page, "Idle", len(expected["Idle"]))
        quiet = page.locator(CARDS, has_text="A-09")  # in a run that waits for a message
        never = page.locator(CARDS, has_text="A-10")
        assert "no run yet" in never.inner_text().casefold()
        assert "no run yet" not in quiet.inner_text().casefold()
        assert page.locator(CARDS, has_text=re.compile("no run yet", re.IGNORECASE)).count() == len(expected["Idle"]) - 1
    finally:
        page.close()
