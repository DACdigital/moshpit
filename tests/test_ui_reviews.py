"""The Reviews view in a real browser, on a phone and on a desktop: start, the history, one review and the decision
on its proposals.

Skipped when playwright, a browser or ui/dist is missing."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from moshpit import appraisal_decide, appraisal_store, db, run_time
from tests.test_time_api import add as add_row, at  # this file has its own add(): the row helper keeps its name
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}
FIGURES = {"role_id": "backend-dev", "tasks_done": 6, "first_pass": 0.5, "review_rounds": 1.5, "test_fail_rate": 0.25,
           "stuck": 1}
EVIDENCE = [{"id": "test:r1", "text": "tests fail: pytest -q <script>x</script>",
             "link": f"/p/{DEMO_ID}/outcomes?task=T-1"}]
REPORT = {
    "summary": "Checks failed before the work was called done.",
    "mvp": {"agent": "A-05", "reasons": [{"text": "Six tasks done.", "evidence": ["test:r1"]}]},
    "great": [{"agent": "A-05", "title": "Small commits", "why": "Easy to review.", "evidence": ["test:r1"],
               "proposal": None}],
    "problems": [{"agent": "A-05", "title": "Failing checks", "text": "Two checks failed.", "evidence": ["test:r1"],
                  "proposal": None}],
}


def add(path, state, subject="crew", report=None):
    c = db.connect(path)
    numbers = {"now": {"agents": {"A-05": FIGURES}, "roles": {}},
               "before": {"agents": {"A-05": {**FIGURES, "tasks_done": 4}}, "roles": {}}}
    aid = appraisal_store.add(c, DEMO_ID, subject, "7d", 1, 2, state, "kit", numbers,
                              {"entries": EVIDENCE, "agents": ["A-05"],
                               **appraisal_decide.at_start(c, DEMO_ID, frozenset(["A-05"]))})
    if report:
        c.execute("UPDATE appraisal SET report = ? WHERE id = ?", (json.dumps(report), aid))
        c.execute("INSERT INTO appraisal_proposal (project_id, appraisal_id, section, item, agent, kind, text, reason,"
                  " target, state) VALUES (?, ?, 'problems', 0, 'A-05', 'agent_text', 'Run the checks before done.',"
                  " 'Two checks failed.', 'test_fail_rate', 'open')", (DEMO_ID, aid))
    c.commit()
    c.close()
    return aid


@pytest.fixture
def server(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:  # reviews are added after: a start sweeps them
        yield f"{base}#/p/{DEMO_ID}", tmp_path / "m.db"


@pytest.fixture(params=list(SIZES))
def page(browser, request, server):  # noqa: F811 - after the server, so that it closes first
    ctx = browser.new_context(viewport=SIZES[request.param])
    page = ctx.new_page()
    yield page
    close_page(page)  # a route handler may still be in flight
    ctx.close()


def fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_history_lists_every_review_and_one_opens(page, server):
    url, path = server
    add(path, "too_few")
    add(path, "failed", "A-05")
    done = add(path, "done", report=REPORT)
    page.goto(f"{url}/reviews")
    rows = page.locator("ul[aria-label='Reviews'] li")
    rows.first.wait_for()
    assert rows.count() == 3  # newest first
    first = rows.nth(0).inner_text()
    assert REPORT["summary"] in first and "1 open, 0 accepted, 0 rejected" in first and "MVP:" in first
    assert "failed" in rows.nth(1).inner_text().lower() and "too few" in rows.nth(2).inner_text().lower()
    assert fits(page)

    rows.nth(0).get_by_role("link").click()
    page.get_by_role("heading", name="Failing checks").wait_for()
    assert page.url.endswith(f"/reviews/{done}")
    headings = page.locator("h2").all_inner_texts()
    assert [h.lower() for h in headings] == ["most valuable agent", "what was great", "problems", "numbers"]
    assert page.get_by_text("Run the checks before done.").is_visible()
    assert page.get_by_text(EVIDENCE[0]["text"]).first.is_visible()  # as text, never as markup
    assert page.get_by_role("link", name=EVIDENCE[0]["text"]).first.get_attribute("href") == "#" + EVIDENCE[0]["link"]
    assert "6 (4)" in page.locator("table[aria-label='Numbers']").inner_text()
    assert fits(page)


def test_the_button_says_that_a_review_is_running_and_about_whom(page, server):
    from playwright.sync_api import expect

    url, path = server
    aid = add(path, "running", "A-05")
    detail, held = f"**/v1/projects/{DEMO_ID}", []
    page.route(detail, held.append)  # who A-05 is stands in the detail of the project
    page.goto(f"{url}/reviews")
    button = page.get_by_role("button", name="A review is running")
    button.wait_for()  # the page is shown after a while, the detail or not
    assert button.inner_text().casefold() == "a review is running"  # no name yet, and no id in its place
    assert button.is_disabled() and page.get_by_text("Writing the review", exact=True).is_visible()

    for route in held:
        route.continue_()
    page.unroute(detail)
    button = page.get_by_role("button", name="A review is running:")
    button.wait_for()
    assert button.is_disabled() and "A-05" not in button.inner_text()  # by the name a person knows
    name = button.inner_text().split(":", 1)[1].strip()
    assert name and page.get_by_text(f"Writing the review of {name}").is_visible()
    page.get_by_label("Who").select_option("crew")
    assert button.is_disabled()  # off for every subject
    assert fits(page)

    c = db.connect(path)
    appraisal_store.end(c, DEMO_ID, aid, "failed")
    c.commit()
    c.close()
    page.reload()
    expect(page.get_by_role("button", name="Start review")).to_be_enabled()  # off until the page has its data


def test_a_review_of_the_whole_crew_is_named_before_the_detail_of_the_project(page, server):
    url, path = server
    add(path, "running")
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.goto(f"{url}/reviews")
    page.get_by_role("button", name="A review is running: the whole crew").wait_for()  # no agent to look up
    assert page.get_by_text("Writing the review of the whole crew", exact=True).is_visible()
    assert held  # and the detail had not arrived


def test_the_history_shows_no_agent_id_until_the_project_has_loaded(page, server):
    url, path = server
    add(path, "done", "A-05", REPORT)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)  # who A-05 is stands in the detail of the project
    page.goto(f"{url}/reviews")
    rows = page.locator("ul[aria-label='Reviews'] li")
    rows.first.wait_for()  # the page is shown after a while, the detail or not
    assert held  # the detail had not arrived
    shown = rows.first.inner_text()
    assert "A-05" not in shown and "Garage Gus" not in shown  # no id in the name's place, and no name yet
    assert "Last 7 days" in shown  # the period still names the row
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    rows.first.get_by_role("link").filter(has_text="Garage Gus").wait_for()  # by the name a person knows
    assert "A-05" not in page.locator("ul[aria-label='Reviews']").inner_text()
    assert fits(page)


def test_the_review_page_shows_no_agent_id_until_the_project_has_loaded(page, server):
    url, path = server
    aid = add(path, "done", "A-05", REPORT)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_role("heading", name="Failing checks").wait_for()  # the review is shown, the detail still held
    assert held
    shown = page.locator("main.content").inner_text()
    assert "A-05" not in shown and "Garage Gus" not in shown  # head, items, proposal, MVP and numbers wait for it
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.get_by_text("Proposal for Garage Gus").wait_for()
    assert "(reviewed)" in page.locator("table[aria-label='Numbers']").inner_text()
    assert "A-05" not in page.locator("main.content").inner_text()
    assert fits(page)


def test_a_project_that_does_not_load_says_so(page, server):
    url, _ = server
    page.route(f"**/v1/projects/{DEMO_ID}", lambda route: route.fulfill(status=500, json={"detail": "FAKE-down"}))
    page.goto(f"{url}/reviews")
    page.get_by_role("alert").filter(has_text="Could not load the project.").wait_for()
    assert page.get_by_role("button", name="Start review").is_disabled()  # off, and the alert says why


def test_the_review_page_shows_the_error_when_the_project_does_not_load(page, server):
    url, path = server
    aid = add(path, "done", "A-05", REPORT)
    page.route(f"**/v1/projects/{DEMO_ID}", lambda route: route.fulfill(status=500, json={"detail": "FAKE-down"}))
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_role("heading", name="Failing checks").wait_for()  # the review itself is there to read
    page.get_by_role("alert").filter(has_text="Could not load the project.").wait_for()  # and the project's error next to it


def test_a_start_with_too_little_done_is_listed(page, server):
    url, _ = server
    page.goto(f"{url}/reviews")
    page.get_by_label("Period").select_option("7d")
    page.get_by_role("button", name="Start review").click()
    page.locator("ul[aria-label='Reviews'] li").first.wait_for()
    assert "too few" in page.locator("ul[aria-label='Reviews'] li").first.inner_text().lower()


def test_the_agent_page_leads_to_its_reviews(page, server):
    url, _ = server
    page.goto(f"{url}/crew")
    page.locator(".card button.open").first.click()
    page.get_by_role("link", name="Reviews of this agent").click()
    page.get_by_label("Who").wait_for()
    assert page.get_by_label("Who").input_value().startswith("A-")


def test_a_refused_start_says_why_and_shows_the_running_review(page, server):
    url, path = server
    add(path, "running")  # somebody else's review
    stale = [True]  # the list as it was before that one began, until the click

    def listed(route):
        if route.request.method == "POST":
            stale[0] = False
        if route.request.method == "GET" and stale[0]:
            route.fulfill(json={"items": []})
        else:
            route.continue_()

    page.route("**/appraisals", listed)
    page.route("**/events*", lambda route: route.abort())  # no event makes the page read again
    read = []
    page.on("response", lambda r: read.append(r) if r.url.endswith("/appraisals") else None)
    page.goto(f"{url}/reviews")
    page.locator("text=No review yet").wait_for()
    while len(read) < 2:  # the page reads once more shortly after it opens
        page.wait_for_event("response")
    page.get_by_role("button", name="Start review").click()
    page.get_by_role("alert").filter(has_text="a review is running: of the whole crew").wait_for()
    page.get_by_role("button", name="A review is running: the whole crew").wait_for()


def test_the_review_writer_cannot_be_picked(page, server):
    url, path = server
    c = db.connect(path)
    c.execute("UPDATE agent SET role_id = 'appraiser', stage_name = 'Liner Notes' WHERE project_id = ? AND id = 'A-05'",
              (DEMO_ID,))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews")
    page.get_by_role("button", name="Start review").wait_for()
    options = page.get_by_label("Who").locator("option")
    options.nth(1).wait_for(state="attached")
    assert "Liner Notes" not in options.all_inner_texts()


def make_writer(path):
    c = db.connect(path)
    role = dict(c.execute("SELECT * FROM role WHERE project_id = ? LIMIT 1", (DEMO_ID,)).fetchone())
    role.update(id="appraiser", uid="writer", name="Review writer")
    c.execute(f"INSERT INTO role ({','.join(role)}) VALUES ({','.join('?' * len(role))})", list(role.values()))
    c.execute("UPDATE agent SET role_id = 'appraiser', stage_name = 'Liner Notes' WHERE project_id = ? AND id = 'A-05'",
              (DEMO_ID,))
    c.commit()
    c.close()


@pytest.mark.parametrize("agent", ["A-05", "A-99"], ids=["the review writer", "no such agent"])
def test_a_link_to_nobody_to_review_starts_a_crew_review(page, server, agent):
    url, path = server
    make_writer(path)
    page.goto(f"{url}/reviews?agent={agent}")
    page.get_by_label("Who").locator("option").nth(1).wait_for(state="attached")
    assert page.get_by_label("Who").input_value() == "crew"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/appraisals")) as sent:
        page.get_by_role("button", name="Start review").click()
    assert sent.value.post_data_json["subject"] == "crew"


def test_the_writers_dialog_has_no_link_to_reviews_of_it(page, server):
    url, path = server
    make_writer(path)
    page.goto(f"{url}/crew")
    page.locator(".card button.open", has_text="Liner Notes").click()
    page.get_by_text("Extra instructions").first.wait_for()  # the dialog has its data
    assert page.get_by_role("link", name="Reviews of this agent").count() == 0


def test_no_review_starts_before_the_agents_are_known(page, server):
    url, _ = server
    page.route(f"**/v1/projects/{DEMO_ID}", lambda route: route.abort())
    page.goto(f"{url}/reviews")
    page.locator("text=No review yet").wait_for()
    assert page.get_by_role("button", name="Start review").is_disabled()


def test_the_start_error_is_gone_after_a_look_at_a_review(page, server):
    url, path = server
    add(path, "done", report=REPORT)
    page.route("**/appraisals", lambda route: route.fulfill(
        status=409, json={"error": {"code": "AGENT_BUSY", "message": "the writer is busy"}})
        if route.request.method == "POST" else route.continue_())
    page.goto(f"{url}/reviews")
    page.get_by_role("button", name="Start review").click()
    page.get_by_role("alert").filter(has_text="the writer is busy").wait_for()
    page.locator("ul[aria-label='Reviews'] li a").first.click()
    page.get_by_role("link", name="All reviews").click()
    page.get_by_role("button", name="Start review").wait_for()
    assert page.get_by_role("alert").count() == 0


def test_the_reviewed_agent_is_marked_and_first_in_the_numbers(page, server):
    url, path = server
    aid = add(path, "done", "A-07", REPORT)
    c = db.connect(path)
    numbers = {"now": {"agents": {"A-05": FIGURES, "A-07": FIGURES}, "roles": {}}, "before": None}
    c.execute("UPDATE appraisal SET numbers = ? WHERE id = ?", (json.dumps(numbers), aid))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews/{aid}")
    rows = page.locator("table[aria-label='Numbers'] tbody tr")
    rows.nth(1).wait_for()
    assert "(reviewed)" in rows.nth(0).inner_text() and "(reviewed)" not in rows.nth(1).inner_text()


def propose(path, kind="agent_text", text="Run the checks before done.", section="problems"):
    aid = add(path, "done", report=REPORT)
    c = db.connect(path)
    c.execute("DELETE FROM appraisal_proposal WHERE appraisal_id = ?", (aid,))
    c.execute("INSERT INTO appraisal_proposal (project_id, appraisal_id, section, item, agent, kind, text, reason,"
              " state) VALUES (?, ?, ?, 0, 'A-05', ?, ?, 'Two checks failed.', 'open')",
              (DEMO_ID, aid, section, kind, text))
    c.commit()
    c.close()
    return aid


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def decided(page, do):
    with page.expect_request(lambda r: r.method == "POST" and "/proposals/" in r.url) as sent:
        do()
    return sent.value


@pytest.mark.parametrize("section", ["problems", "great"])
def test_an_accepted_text_change_shows_its_gate(page, server, section):
    url, path = server
    aid = propose(path, section=section)
    page.goto(f"{url}/reviews/{aid}")
    sent = decided(page, button(page, "Accept").click)
    assert sent.url.endswith(f"/{aid}/proposals/{section}/0") and sent.post_data_json == {"action": "accept"}
    gate = page.get_by_role("link", name="gate AP-")
    gate.wait_for()
    assert "accepted" in page.locator(".card", has=gate).inner_text()
    assert button(page, "Accept").count() == 0 and button(page, "Reject").count() == 0
    assert fits(page)


def test_a_rejected_proposal_stays_readable(page, server):
    url, path = server
    aid = propose(path)
    page.goto(f"{url}/reviews/{aid}")
    assert decided(page, button(page, "Reject").click).post_data_json == {"action": "reject"}
    page.get_by_text("rejected", exact=True).wait_for()
    assert page.get_by_text("Run the checks before done.").is_visible() and button(page, "Accept").count() == 0


@pytest.mark.parametrize("kind", ["agent_text", "role_text"])
def test_change_shows_the_difference_to_the_text_in_use(page, server, kind):
    url, path = server
    aid = propose(path, kind)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    box = page.get_by_label("Text to add")
    assert box.input_value() == "Run the checks before done."
    diff = page.locator("pre.diff")
    diff.wait_for()
    assert "+Run the checks before done." in diff.inner_text()
    box.fill("Run every check before done.")
    assert diff.count() == 0  # it was the difference of another text
    button(page, "Show the difference").click()
    diff.wait_for()
    assert "+Run every check before done." in diff.inner_text()
    assert fits(page)
    sent = decided(page, button(page, "Accept").click)
    assert sent.post_data_json == {"action": "accept", "text": "Run every check before done."}
    page.get_by_role("link", name="gate AP-").wait_for()
    assert box.count() == 0


def test_cancel_drops_the_change(page, server):
    url, path = server
    aid = propose(path)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    page.get_by_label("Text to add").fill("Something else.")
    button(page, "Cancel").click()
    assert page.get_by_label("Text to add").count() == 0
    assert decided(page, button(page, "Accept").click).post_data_json == {"action": "accept"}


def test_an_accepted_mix_of_tasks_is_recorded_without_a_gate(page, server):
    url, path = server
    aid = propose(path, "task_mix", "Give fewer database tasks.")
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    page.get_by_label("Decision").fill("Give no database tasks.")
    assert button(page, "Show the difference").count() == 0 and page.locator("pre.diff").count() == 0
    decided(page, button(page, "Accept").click)
    page.get_by_text("accepted, recorded for the planner").wait_for()
    assert page.get_by_role("link", name="gate AP-").count() == 0


@pytest.mark.parametrize("model, shown", [("opus", "opus"), ("local:box/qwen", "qwen (local, on box)")])
def test_a_change_of_model_shows_the_old_and_the_new_one_before_the_yes(page, server, model, shown):
    url, path = server
    aid = propose(path, "model", model)
    page.goto(f"{url}/reviews/{aid}")
    line = page.get_by_text(f"Model: sonnet -> {shown}", exact=True)
    line.wait_for()
    assert page.locator(".card", has=line).locator("pre").count() == 0  # no raw setting beside it
    button(page, "Change").click()
    page.get_by_label("New model").fill("haiku")
    page.get_by_text("Model: sonnet -> haiku", exact=True).wait_for()
    assert fits(page)
    button(page, "Cancel").click()
    line.wait_for()


def test_the_model_line_names_no_old_model_before_the_agents_are_known(page, server):
    url, path = server
    aid = propose(path, "model", "opus")
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)  # the project's detail, with its agents
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_text("Proposed model: opus", exact=True).wait_for()
    assert page.get_by_text("Model: ", exact=False).filter(has_text="->").count() == 0


def test_an_accepted_change_of_model_is_shown_as_done(page, server):
    url, path = server
    aid = propose(path, "model", "opus")
    page.goto(f"{url}/reviews/{aid}")
    assert decided(page, button(page, "Accept").click).post_data_json == {"action": "accept"}
    page.get_by_text("accepted, the model is changed").wait_for()
    # what was written is not kept with the proposal (a person may have changed it), so the card says what was proposed
    assert page.get_by_text("Proposed model: opus", exact=True).is_visible()
    assert page.get_by_text("Model: sonnet").count() == 0 and button(page, "Accept").count() == 0


def test_an_open_proposal_says_no_state_and_a_reason_that_repeats_the_problem_once(page, server):
    url, path = server
    aid = propose(path)  # its reason is the problem's own text
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Accept").wait_for()
    card = page.locator(".card", has=button(page, "Accept"))
    assert card.get_by_text("Two checks failed.", exact=True).count() == 1
    assert card.get_by_text("open", exact=True).count() == 0


def test_a_refused_decision_says_why_and_shows_how_it_stands(page, server):
    url, path = server
    aid = propose(path)

    def decided_meanwhile(route):  # somebody else is first: not before the click, or a re-read takes the button away
        c = db.connect(path)
        c.execute("UPDATE appraisal_proposal SET state = 'rejected' WHERE appraisal_id = ?", (aid,))
        c.commit()
        c.close()
        route.continue_()

    page.route("**/proposals/**", decided_meanwhile)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Accept").click()
    page.get_by_role("alert").filter(has_text="This proposal is already rejected.").wait_for()
    page.get_by_text("rejected", exact=True).wait_for()
    assert button(page, "Accept").count() == 0


def test_the_menu_leads_to_the_reviews(page, server):
    url, _ = server
    page.goto(url)
    if page.viewport_size["width"] < 800:
        button(page, "More").click()
    page.locator("#side nav a", has_text="Reviews").click()
    page.get_by_role("heading", name="Reviews", exact=True).wait_for()
    assert page.url.endswith("/reviews")


def test_a_refused_change_says_why_and_keeps_what_was_typed(page, server):
    url, path = server
    aid = propose(path)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    page.locator("pre.diff").wait_for()
    box = page.get_by_label("Text to add")
    box.fill("")
    button(page, "Show the difference").click()
    page.get_by_text("No difference to the current text.").wait_for()
    page.route("**/preview", lambda route: route.fulfill(
        status=422, json={"error": {"code": "BAD_PROMPT_TEXT", "message": "too long"}}))
    box.fill("x")
    button(page, "Show the difference").click()
    page.get_by_role("alert").filter(has_text="No difference to show.").wait_for()
    box.fill("")
    button(page, "Accept").click()
    page.get_by_role("alert").filter(has_text="Write the text.").wait_for()
    assert box.input_value() == "" and button(page, "Reject").is_enabled()


def test_the_text_waits_while_its_difference_is_read(page, server):
    url, path = server
    aid = propose(path)
    held = []
    page.route("**/preview", held.append)
    page.goto(f"{url}/reviews/{aid}")
    with page.expect_request("**/preview"):
        button(page, "Change").click()
    box = page.get_by_label("Text to add")
    assert not box.is_editable()  # the answer is about the text as it is now
    held[0].continue_()
    page.locator("pre.diff").wait_for()
    assert box.is_editable()


def test_every_button_of_a_proposal_can_be_read(page, server):
    url, path = server
    aid = propose(path)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    page.locator("pre.diff").wait_for()
    for name in ("Accept", "Cancel", "Reject"):
        ratio = button(page, name).evaluate("""e => {
          const light = (c) => c.match(/[\\d.]+/g).slice(0, 3).map(v => v / 255)
            .map(v => v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
            .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0)
          let under = e
          while (getComputedStyle(under).backgroundColor === 'rgba(0, 0, 0, 0)') under = under.parentElement
          const [a, b] = [light(getComputedStyle(e).color), light(getComputedStyle(under).backgroundColor)]
          return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
        }""")
        assert ratio >= 4.5, (name, ratio)


def test_the_buttons_wait_while_a_decision_is_on_its_way(page, server):
    url, path = server
    aid = propose(path)
    held, reads = [], []
    page.route("**/proposals/**", held.append)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Change").click()
    page.locator("pre.diff").wait_for()
    with page.expect_request("**/proposals/**"):
        button(page, "Accept").click()
    for name in ("Accept", "Cancel", "Reject"):
        assert button(page, name).is_disabled(), name
    page.route(f"**/appraisals/{aid}", reads.append)  # the review as it is after the decision is still to come
    with page.expect_request(f"**/appraisals/{aid}"):
        held[0].continue_()
    page.wait_for_timeout(100)  # for the page to take the answer to the decision
    assert button(page, "Accept").is_disabled() and button(page, "Reject").is_disabled()
    for route in reads:
        route.continue_()
    page.get_by_role("link", name="gate AP-").wait_for()


def test_the_proposal_buttons_wait_for_the_agents_name(page, server):
    url, path = server
    aid = propose(path)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.goto(f"{url}/reviews/{aid}")
    button(page, "Accept").wait_for()  # the review is shown, the detail still held
    assert held
    for name in ("Accept", "Change", "Reject"):
        assert button(page, name).is_disabled(), name  # the proposal names nobody yet: nothing can be decided
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.get_by_text("Proposal for Garage Gus").wait_for()
    for name in ("Accept", "Change", "Reject"):
        assert button(page, name).is_enabled(), name


def test_the_held_name_lines_do_not_move_when_the_name_arrives(page, server):
    url, path = server
    aid = propose(path)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.goto(f"{url}/reviews/{aid}")
    card = page.locator(".card", has_text="Failing checks")
    text = card.get_by_text("Two checks failed.").first  # the item's text: below both held lines (the MVP heading, the name line), above the proposal heading
    text.wait_for()  # the review is shown, the detail still held

    def top():
        return text.evaluate("e => e.getBoundingClientRect().top + window.scrollY")

    before = top()
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.get_by_text("Proposal for Garage Gus").wait_for()  # the name has arrived
    assert abs(top() - before) <= 1, f"the item text moved {top() - before:.0f}px: {before} -> {top()}"  # the held lines held
    # On a phone the proposal heading itself wraps when "for Garage Gus" arrives (one extra line, 19px, Accept goes
    # down with it). The heading sits below this probe, so the wrap is out of this test's scope.


def test_the_numbers_show_the_stops_and_the_wait_and_a_problem_may_be_the_crews(page, server):
    url, path = server
    report = {**REPORT, "problems": [{**REPORT["problems"][0], "agent": "crew", "title": "Stopped twice"}]}
    aid = add(path, "done", report=report)
    c = db.connect(path)
    numbers = {"now": {"agents": {"A-05": {**FIGURES, "merge_fails": 3, "stopped": 1}}, "roles": {},
                       "questions": {"to_person": 2, "waited_seconds": 3900}}, "before": None}
    c.execute("UPDATE appraisal SET numbers = ? WHERE id = ?", (json.dumps(numbers), aid))
    c.execute("DELETE FROM appraisal_proposal WHERE appraisal_id = ?", (aid,))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews/{aid}")
    table = page.locator("table[aria-label='Numbers']")
    table.wait_for()
    heads = [h.lower() for h in table.locator("th").all_inner_texts()]
    cells = table.locator("tbody tr td").all_inner_texts()
    assert (cells[heads.index("merge fails")], cells[heads.index("stopped")]) == ("3", "1")
    assert page.get_by_text("Questions to a person: 2, the project waited 65 min").is_visible()
    assert "whole crew" in page.locator(".card", has=page.get_by_role("heading", name="Stopped twice")).inner_text()
    assert fits(page)


def test_an_older_review_without_these_numbers_still_shows(page, server):
    url, path = server
    aid = add(path, "done", report=REPORT)
    page.goto(f"{url}/reviews/{aid}")
    table = page.locator("table[aria-label='Numbers']")
    table.wait_for()
    assert "n/a" in table.inner_text() and page.get_by_text("Questions to a person").count() == 0


def work(path, agent, n, when=100):
    """`n` tasks of `agent` of the demo project, marked done at `when` seconds and the seconds after."""
    c = db.connect(path)
    have = c.execute("SELECT COUNT(*) FROM task WHERE project_id = ?", (DEMO_ID,)).fetchone()[0]
    for k in range(n):
        tid = f"U-{have + k + 1}"
        add_row(SimpleNamespace(db=c), "task", project_id=DEMO_ID, id=tid, uid=tid, phase_id="build", title=tid,
                status="done", branch=tid, created_by="t", created_at=at(when + k))
        c.execute("UPDATE task SET agent_id = ?, owns = ? WHERE id = ?", (agent, '["a.py"]', tid))
        add_row(SimpleNamespace(db=c), "audit_event", project_id=DEMO_ID, uid=f"done-{tid}", ts=at(when + k),
                actor_type="moshpit", actor_id="moshpit", action="changed task status", object_type="task",
                object_id=tid, detail='{"to": "done"}', created_at=at(when + k))
    c.commit()
    c.close()


def test_the_review_view_suggests_a_review_at_ten_done_tasks(page, server):
    url, path = server
    work(path, "A-05", 10)
    page.goto(f"{url}/reviews")
    page.get_by_text("No review yet").wait_for()  # the view has loaded: the line is either there or not
    lines = page.locator("p.sub", has_text="Time for a review")
    assert lines.count() == 1
    assert lines.first.inner_text().endswith("10 finished tasks, not reviewed yet. Time for a review.")
    assert fits(page)


def ago(seconds):
    """An ISO timestamp `seconds` ago: the seed clock of the last-change tests, not a wait."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat(timespec="seconds")


MIN_REPORT = {"summary": "The last change and the work since it.", "mvp": None, "great": [],
              "problems": [{"agent": "A-05", "title": "A problem", "text": "Something to fix.", "evidence": [],
                            "proposal": None}]}  # the seeded proposal attaches to problems[0] when the review is read


def seeded(path, *, agent="A-05", kind="model", target="first_pass", before=0.4, tasks=5,
           verdicts=None, outcomes=None, stuck=0, subject="crew"):
    """A done review of `subject` with one applied change of `agent` and its window: `tasks` done tasks whose
    first build run started half an hour ago, so a change applied an hour ago covers them. `verdicts`, `outcomes`
    and `stuck` fill the window with reviews, test results and stuck gates."""
    c = db.connect(path)
    ns = SimpleNamespace(db=c)
    now = run_time.seconds(db.now())
    aid = appraisal_store.add(c, DEMO_ID, subject, "all", None, now + 3600, "done", "kit",
                              {"now": {"agents": {}, "roles": {}}, "before": None})
    c.execute("UPDATE appraisal SET report = ? WHERE id = ?", (json.dumps(MIN_REPORT), aid))
    if kind in ("agent_text", "role_text"):
        add_row(ns, "approval", project_id=DEMO_ID, id=f"AP-{aid}", uid=f"AP-{aid}", gate="role", title="gate",
                agent_id=agent, payload="{}", configured_mode="human", mode="human", status="approved",
                decided_at=ago(3600), created_at=ago(7200))
        add_row(ns, "appraisal_proposal", project_id=DEMO_ID, appraisal_id=aid, section="problems", item=0,
                agent=agent, kind=kind, text="t", reason="r", target=target, target_value=before,
                state="accepted", approval_id=f"AP-{aid}")
    else:
        add_row(ns, "appraisal_proposal", project_id=DEMO_ID, appraisal_id=aid, section="problems", item=0,
                agent=agent, kind=kind, text="t", reason="r", target=target, target_value=before,
                state="accepted", applied_at=ago(3600))
    have = c.execute("SELECT COUNT(*) FROM task WHERE project_id = ?", (DEMO_ID,)).fetchone()[0]
    for k in range(tasks):
        tid = f"W-{have + k + 1}"
        start = ago(1800 - 10 * k)
        add_row(ns, "task", project_id=DEMO_ID, id=tid, uid=tid, phase_id="build", title=tid, status="done",
                branch=tid, created_by="t", created_at=start)
        c.execute("UPDATE task SET agent_id = ?, owns = ? WHERE id = ?", (agent, '["a.py"]', tid))
        add_row(ns, "audit_event", project_id=DEMO_ID, uid=f"done-{tid}", ts=start, actor_type="moshpit",
                actor_id="moshpit", action="changed task status", object_type="task", object_id=tid,
                detail='{"to": "done"}', created_at=start)
        add_row(ns, "run", project_id=DEMO_ID, id=f"WR-{tid}", uid=f"WR-{tid}", agent_id=agent, task_id=tid,
                mode="build", status="finished", exit_reason="completed", started_at=start, ended_at=ago(1700),
                created_at=start)
        if verdicts:
            add_row(ns, "review", project_id=DEMO_ID, uid=f"rv-{tid}", task_id=tid, verdict=verdicts[k % len(verdicts)],
                    summary="", findings="[]", created_at=ago(1750))
        if outcomes and k < len(outcomes):
            add_row(ns, "test_result", project_id=DEMO_ID, uid=f"tr-{tid}", task_id=tid, kind="tests",
                    command="scripts/test.sh", outcome=outcomes[k], ran_at=ago(1740))
        if k < stuck:
            add_row(ns, "approval", project_id=DEMO_ID, id=f"AP-{aid}-s{k}", uid=f"AP-{aid}-s{k}", gate="stuck",
                    title=f"stuck {k}", agent_id=agent, task_id=tid, payload="{}", configured_mode="human",
                    mode="human", status="open", created_at=ago(1750))
    c.commit()
    c.close()
    return aid


def test_the_last_change_line_shows_each_number_as_the_numbers_table_formats_it(page, server):
    url, path = server
    seeded(path, agent="A-01", target="stuck", before=2, stuck=2)
    seeded(path, agent="A-05", target="first_pass", before=0.4, verdicts=["approve"] * 5)
    seeded(path, agent="A-06", target="test_fail_rate", before=None, outcomes=["pass", "fail"])
    seeded(path, agent="A-07", target="review_rounds", before=1.5,
           verdicts=["approve", "changes", "approve", "changes", "approve"])
    aid = review_id(path)
    page.goto(f"{url}/reviews/{aid}")
    lines = page.locator("p.sub", has_text="Last change for")
    lines.first.wait_for()  # the review and the project's detail arrive after the page load; all four lines render in one commit
    assert [t for t in lines.all_inner_texts()] == [
        "Last change for Riff Raff: Change the model. Stuck: 2 before, 2 after.",
        "Last change for Garage Gus: Change the model. First pass: 40% before, 100% after.",
        "Last change for Neon Nina: Change the model. Test fails: n/a before, 50% after.",
        "Last change for Sir Nitpick: Change the model. Review rounds: 1.5 before, 1.0 after.",
    ]
    assert fits(page)


def review_id(path):
    """The id of a done review of the demo project: any of the seeded ones answers the same four lines."""
    return db.connect(path).execute("SELECT id FROM appraisal WHERE project_id = ? AND state = 'done'"
                                    " ORDER BY created_at DESC, rowid DESC LIMIT 1", (DEMO_ID,)).fetchone()[0]


def test_a_change_with_too_few_tasks_since_says_too_early(page, server):
    url, path = server
    aid = seeded(path, tasks=4, verdicts=["approve"] * 4)
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_text("Last change for Garage Gus: Change the model. Too early to say.").wait_for()
    assert fits(page)


def test_the_last_change_line_waits_for_the_agents_name(page, server):
    url, path = server
    aid = seeded(path, verdicts=["approve"] * 5)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_role("heading", name="What was great").wait_for()  # the review is shown, the detail still held
    assert held
    assert "Last change" not in page.locator("main.content").inner_text()
    assert page.get_by_role("heading", name="Did the last change help?").count() == 0  # the heading waits for the line
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.get_by_text("Last change for Garage Gus: Change the model. First pass: 40% before, 100% after.").wait_for()
    assert fits(page)


def test_a_long_stage_name_wraps_as_plain_text(page, server):
    url, path = server
    aid = seeded(path, verdicts=["approve"] * 5)
    c = db.connect(path)
    c.execute("UPDATE agent SET stage_name = ? WHERE id = 'A-05'",
              ("<b>Garage</b> Gus with a stage name long enough that it must wrap on a narrow phone screen",))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews/{aid}")
    line = page.locator("p.sub", has_text="Last change for").first
    line.wait_for()
    assert "<b>Garage</b> Gus with a stage name long enough" in line.inner_text()  # the raw characters, as text
    assert line.locator("b").count() == 0  # never as markup
    assert fits(page)


def test_the_last_change_lines_sit_under_their_heading_as_one_list(page, server):
    url, path = server
    seeded(path, agent="A-01", target="stuck", before=2, stuck=2)
    seeded(path, agent="A-05", target="first_pass", before=0.4, verdicts=["approve"] * 5)
    aid = review_id(path)
    page.goto(f"{url}/reviews/{aid}")
    head = page.get_by_role("heading", name="Did the last change help?", level=2)
    head.wait_for()  # the review and the project's detail arrive after the page load; the heading and the lines render together
    great = page.get_by_role("heading", name="What was great")
    assert head.evaluate("el => el.tagName") == great.evaluate("el => el.tagName")  # the same element as "What was great"
    lines = page.locator("p.sub", has_text="Last change for")
    lines.last.wait_for()
    assert lines.count() == 2
    parents = lines.evaluate_all("els => els.map(el => el.parentElement === els[0].parentElement)")
    assert all(parents)  # one list: every line in a single container
    first = lines.nth(0).bounding_box()
    second = lines.nth(1).bounding_box()
    assert second["y"] - (first["y"] + first["height"]) <= 8  # close together: the 18 px grid gap between the lines is gone
    assert fits(page)


def test_the_heading_is_gone_when_no_change_helped(page, server):
    url, path = server
    aid = seeded(path, kind="none")  # a change of kind none is no change: the review has no last-change line
    page.goto(f"{url}/reviews/{aid}")
    page.get_by_role("heading", name="What was great").wait_for()  # the review is shown: the heading is either there or not
    assert page.get_by_role("heading", name="Did the last change help?").count() == 0
    assert page.locator("p.sub", has_text="Last change for").count() == 0
    assert fits(page)


def test_the_suggestion_counts_since_the_last_review_and_not_all(page, server):
    url, path = server
    work(path, "A-05", 4)  # done before the review: not counted
    c = db.connect(path)
    # the review ends at 500 s of the test clock: the four tasks above are before it, the ten below are after
    appraisal_store.add(c, DEMO_ID, "A-05", "7d", run_time.seconds(at(0)), run_time.seconds(at(500)), "done", "kit", {})
    c.commit()
    c.close()
    work(path, "A-05", 10, when=600)
    page.goto(f"{url}/reviews")
    lines = page.locator("p.sub", has_text="Time for a review")
    lines.first.wait_for()
    assert lines.count() == 1
    assert lines.first.inner_text().endswith("10 finished tasks since the last review. Time for a review.")
    assert fits(page)


def test_clicking_the_name_in_the_line_selects_that_agent_under_who(page, server):
    url, path = server
    work(path, "A-05", 10)
    page.goto(f"{url}/reviews")
    lines = page.locator("p.sub", has_text="Time for a review")
    lines.first.wait_for()
    page.get_by_role("button", name="Garage Gus").click()
    assert page.get_by_label("Who").input_value() == "A-05"
    assert page.get_by_role("button", name="Start review").is_visible()  # a selection starts nothing
    assert page.locator("p.sub", has_text="more").count() == 0  # one due: no count line at all
    assert fits(page)


def test_more_than_three_agents_due_show_three_lines_and_a_count(page, server):
    url, path = server
    for agent in ("A-01", "A-05", "A-06", "A-08"):
        work(path, agent, 10)
    page.goto(f"{url}/reviews")
    lines = page.locator("p.sub", has_text="Time for a review")
    lines.first.wait_for()
    assert lines.count() == 3
    assert page.get_by_text("and 1 more").is_visible()
    assert fits(page)


def test_the_line_names_no_agent_until_the_project_has_loaded(page, server):
    url, path = server
    work(path, "A-05", 10)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)  # who A-05 is stands in the detail of the project
    page.goto(f"{url}/reviews")
    page.get_by_text("No review yet").wait_for()  # the reviews arrived: a line would be there if the name were known
    assert held  # the detail had not arrived
    assert page.locator("p.sub", has_text="Time for a review").count() == 0
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.locator("p.sub", has_text="Time for a review").first.wait_for()
    assert fits(page)


def test_the_name_button_in_the_line_is_tappable_on_a_phone(page, server):
    url, path = server
    work(path, "A-05", 10)
    page.goto(f"{url}/reviews")
    lines = page.locator("p.sub", has_text="Time for a review")
    lines.first.wait_for()
    button = page.get_by_role("button", name="Garage Gus")
    if page.viewport_size["width"] <= 900:  # the width the touch-height media query lives under
        assert button.bounding_box()["height"] >= 44  # the height the other controls keep on a phone
    assert fits(page)


def test_the_count_of_more_agents_waits_for_the_project_to_load(page, server):
    url, path = server
    for agent in ("A-01", "A-05", "A-06", "A-08"):
        work(path, agent, 10)
    held = []
    page.route(f"**/v1/projects/{DEMO_ID}", held.append)  # the count needs the detail of the project
    page.goto(f"{url}/reviews")
    page.get_by_text("No review yet").wait_for()  # the reviews arrived: a count line would be there if the detail were
    assert held  # the detail had not arrived
    assert page.get_by_text("and 1 more").count() == 0
    for route in held:
        route.continue_()
    page.unroute(f"**/v1/projects/{DEMO_ID}")
    page.get_by_text("and 1 more").wait_for()
    assert fits(page)


def test_under_ten_done_tasks_the_review_view_suggests_nothing(page, server):
    url, path = server
    work(path, "A-05", 9)
    page.goto(f"{url}/reviews")
    page.get_by_text("No review yet").wait_for()
    assert page.locator("p.sub", has_text="Time for a review").count() == 0
