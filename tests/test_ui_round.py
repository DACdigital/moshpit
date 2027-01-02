"""The round page, the start card and "Start now" in a real browser at 390 and 1280. The server's answers about the
round are given by the test and every action is caught: no agent starts here. The server side is in test_rounds_page.

Skipped when playwright, a browser or ui/dist is missing."""

from pathlib import Path

import pytest

from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

SHOTS: Path | None = None  # set by hand to keep pictures of the page

ROUND = {"number": 1, "status": "questions", "mid": "M3", "name": "Find old tickets",
         "goal": "The desk finds an old answer in under a minute.", "features": ["Search by word", "Filter by customer"],
         "delivers": None, "screens": False, "built": ["R-1 Tickets"], "sections": 18, "changes": [], "card": None,
         "working": None, "stopped": None, "why": None, "meanwhile": None}
SIGN = {**ROUND, "status": "sign", "delivers": "A word finds tickets.", "screens": True,
        "card": {"id": "P-1", "mode": "human"},
        "changes": [{"section": "scope", "title": "Scope", "doc": "brief", "was": "Phase 2: answer from one page",
                     "text": "Phase 2: answer from one page\nPhase 3: find old tickets by word and by customer"},
                    {"section": "out_of_scope", "title": "Out of scope", "doc": "brief", "was": "Search in old tickets",
                     "text": "Search inside attachments"}]}


@pytest.fixture
def base(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as url:
        yield url


@pytest.fixture(params=[390, 1280])
def page(request, browser):  # noqa: F811
    p = browser.new_page(viewport={"width": request.param, "height": 900})
    p.width = request.param
    yield p
    close_page(p)


def posts(page, pattern, status=200, body=None):
    """Requests that would start or decide something, caught and recorded."""
    got = []

    def answer(route):
        if route.request.method != "POST":
            return route.fallback()
        got.append((route.request.url.split("/v1/projects/", 1)[-1], route.request.post_data_json))
        route.fulfill(status=status, json={} if body is None else body)

    page.route(pattern, answer)
    return got


def shown(page, round_):
    page.route("**/round", lambda r: r.fulfill(json={"round": round_}))


def look(page, name):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    if SHOTS:
        page.screenshot(path=SHOTS / f"9-{name}-{page.width}.png", full_page=True)


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def test_the_questions_of_the_round_are_answered_on_its_page(base, page):
    agents = page.request.get(f"{base}/v1/projects/{DEMO_ID}").json()["agents"]
    analyst = next(a["id"] for a in agents if a["role_id"] == "analyst")
    asked = {"id": "Q-1", "gate": "stuck", "status": "open", "mode": "human", "title": "q", "agent_id": analyst,
             "created_at": "2027-01-01T10:00:00+00:00",
             "payload": {"number": 41, "question": "Should search also read the answers?", "why": "It decides the index."}}
    shown(page, {**ROUND, "meanwhile": "M2"})
    page.route("**/approvals?*", lambda r: r.fulfill(json={"items": [asked]}))
    decided = posts(page, "**/decide")
    dropped = posts(page, "**/round/drop")
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    page.get_by_role("heading", name="M3 Find old tickets").wait_for()
    page.get_by_text("Built: R-1 Tickets").wait_for()
    page.get_by_text("Waiting for you: 1 question. The crew goes on with M2 meanwhile, and the signed brief stays as it is"
                     " until you sign the change.").wait_for()
    if page.width > 900:  # the menu is folded away on a phone
        marked = page.locator("#side nav a.on")
        assert [t.lower() for t in marked.all_inner_texts()] == ["roadmap"]
    page.get_by_label("Your answer to Q-41").fill("Both")
    look(page, "questions")
    button(page, "Answer").click()
    page.get_by_text("Sent.").wait_for()
    assert decided[0][1]["answer"] == "Both"
    button(page, "Drop this round").click()
    page.get_by_role("dialog").get_by_text("M3 stays on the roadmap for later. Nothing of the brief changes. Questions"
                                           " already asked stay open").wait_for()
    assert not dropped  # asked first
    # not "networkidle": it is reached once per page load, so it need not wait for this click's request
    with page.expect_response("**/round/drop"):
        button(page, "Drop it").click()
    assert len(dropped) == 1


def test_without_other_work_the_page_claims_none(base, page):
    agents = page.request.get(f"{base}/v1/projects/{DEMO_ID}").json()["agents"]
    analyst = next(a["id"] for a in agents if a["role_id"] == "analyst")
    asked = [{"id": f"Q-{n}", "gate": "stuck", "status": "open", "mode": "human", "title": "q", "agent_id": analyst,
              "created_at": "2027-01-01T10:00:00+00:00", "payload": {"number": n, "question": f"Question {n}?"}}
             for n in (41, 42)]
    shown(page, ROUND)
    page.route("**/approvals?*", lambda r: r.fulfill(json={"items": asked}))
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    page.get_by_text("Waiting for you: 2 questions. The signed brief stays as it is until you sign the change.").wait_for()


def test_the_signature_stays_in_view_under_long_changes(base, page):
    from playwright.sync_api import expect

    long = "\n".join(f"Line {n} of a long section." for n in range(80))
    shown(page, {**SIGN, "changes": [{**SIGN["changes"][0], "text": long}]})
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    button(page, "Sign it").wait_for()
    asked, changes = (page.get_by_role("region", name=n).bounding_box() for n in ("What you asked for", "What changes"))
    if page.width > 900:  # two columns
        assert changes["x"] >= asked["x"] + asked["width"]
        expect(button(page, "Sign it")).to_be_in_viewport()
    else:
        assert changes["y"] > asked["y"] + asked["height"]
    page.get_by_text("Your signature writes this section and starts the design.").wait_for()
    look(page, "sign-long")


def test_a_signature_that_is_being_written_shows_no_list(base, page):
    shown(page, {**SIGN, "card": None, "changes": []})
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    page.get_by_text("The signature is being written.").wait_for()
    assert page.get_by_role("region", name="What changes").count() == 0
    assert button(page, "Sign it").count() == 0


def test_the_change_is_shown_line_by_line_and_signed(base, page):
    shown(page, SIGN)
    decided = posts(page, "**/decide")
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    page.get_by_text("2 of 18 sections. The others stay word for word.").wait_for()
    added = page.locator("pre.diff .add")
    assert "+ Phase 3: find old tickets by word and by customer" in added.first.inner_text()
    assert page.locator("pre.diff .del").first.inner_text().startswith("- Search in old tickets")
    page.get_by_text("writes these 2 sections and starts the design").wait_for()
    look(page, "sign")
    button(page, "Ask for changes").click()
    page.get_by_role("dialog", name="What should change?").get_by_label("Note").fill("Too wide.")
    # not "networkidle": it is reached once per page load, so it need not wait for this click's request
    with page.expect_response("**/decide"):
        page.get_by_role("dialog").get_by_role("button", name="Send", exact=True).click()
    with page.expect_response("**/decide"):
        button(page, "Sign it").click()
    assert [(b["outcome"], b.get("note")) for _, b in decided] == [("reject", "Too wide."), ("approve", None)]


def test_a_refused_restart_is_said_on_the_page(base, page):
    shown(page, {**ROUND, "stopped": "analyst", "why": "the seat login failed"})
    got = posts(page, "**/round/retry", 409, {"error": {"code": "START_FAILED", "message": "the analyst could not start"}})
    page.goto(f"{base}/#/p/{DEMO_ID}/round")
    page.get_by_role("heading", name="The analyst stopped").wait_for()
    page.get_by_text("Reason: the seat login failed.").wait_for()
    button(page, "Start it again").click()
    page.get_by_role("alert").get_by_text("the analyst could not start").wait_for()
    look(page, "stopped")
    assert len(got) == 1


def start_card(page):
    def answer(route):
        body = route.fetch().json()
        body["action"] = {"kind": "idle", "title": "M2 is done. What is next?", "screen": None, "primary": "Start M3",
                          "detail": "M3 Find old tickets is next on the roadmap.", "do": "start_milestone", "item": "M3"}
        route.fulfill(json=body)

    page.route("**/next", answer)


def test_the_home_card_starts_the_next_milestone(base, page):
    shown(page, ROUND)
    start_card(page)
    started = posts(page, "**/start", 201)
    page.goto(f"{base}/#/p/{DEMO_ID}")
    button(page, "Start M3").wait_for()
    look(page, "home")
    button(page, "Start M3").click()
    page.get_by_role("heading", name="M3 Find old tickets").wait_for()
    assert started[0][0] == f"{DEMO_ID}/roadmap/future/M3/start"


def test_something_else_can_be_started_now(base, page):
    shown(page, ROUND)
    start_card(page)
    kept = posts(page, "**/roadmap/future", 201, {"id": "M3"})
    started = posts(page, "**/start", 201)
    page.goto(f"{base}/#/p/{DEMO_ID}")
    button(page, "Something else").click()
    dialog = page.get_by_role("dialog", name="What do you want next?")
    dialog.get_by_label("Name").fill("German customers")
    dialog.get_by_label("What should be better then?").fill("A German ticket is understood.")
    look(page, "start-now")
    dialog.get_by_role("button", name="Start now").click()
    page.get_by_role("heading", name="M3 Find old tickets").wait_for()
    assert (len(kept), len(started)) == (1, 1)


def kept_card(page):
    def answer(route):
        body = route.fetch().json()
        body["phases"].append({"id": "M3", "name": "Find old tickets", "position": 9, "lane": "later", "after": [],
                               "future": True, "goal": "Old answers are found.", "features": [], "blocked_by": [],
                               "items": [], "progress": {"tasks_done": 0, "tasks_total": 0, "scenarios_pass": 0,
                                                         "scenarios_total": 0, "pct": 0}})
        route.fulfill(json=body)

    page.route("**/roadmap/view", answer)


def test_the_roadmap_card_starts_a_kept_milestone(base, page):
    round_ = {"round": None}
    page.route("**/round", lambda r: r.fulfill(json=round_))
    kept_card(page)
    started = posts(page, "**/start", 201)
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    button(page, "Start M3").click()
    page.wait_for_url(f"**/p/{DEMO_ID}/round")
    assert started[0][0] == f"{DEMO_ID}/roadmap/future/M3/start"
    round_["round"] = ROUND
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    link = page.get_by_role("link", name="It is being prepared: see the step it is in")
    link.wait_for()
    assert button(page, "Start M3").count() == 0
    link.click()
    page.get_by_role("heading", name="M3 Find old tickets").wait_for()


def test_a_refused_start_now_says_that_it_was_kept(base, page):
    start_card(page)
    kept = posts(page, "**/roadmap/future", 201, {"id": "M3"})
    posts(page, "**/start", 409, {"error": {"code": "START_FAILED", "message": "the analyst could not start"}})
    page.goto(f"{base}/#/p/{DEMO_ID}")
    button(page, "Something else").click()
    dialog = page.get_by_role("dialog", name="What do you want next?")
    dialog.get_by_label("Name").fill("German customers")
    dialog.get_by_label("What should be better then?").fill("A German ticket is understood.")
    dialog.get_by_role("button", name="Start now").click()
    dialog.get_by_role("alert").get_by_text("Kept as M3, but not started.").wait_for()
    assert dialog.get_by_role("button", name="Start now").is_disabled()
    assert dialog.get_by_role("button", name="Keep for later").is_disabled()
    look(page, "start-refused")
    dialog.get_by_role("button", name="Close").last.click()
    dialog.wait_for(state="detached")
    assert len(kept) == 1
