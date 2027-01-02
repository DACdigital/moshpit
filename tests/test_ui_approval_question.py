"""An approval the lead passed on with plain fields, in a real browser: the card shows the question, why it is the
person's, every option with what happens and the recommended mark. On a spec approval the options are the buttons.
Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.test_approvals import LEAD
from tests.test_ui_question_plain import browser, fits, serve, url  # noqa: F401  (fixtures and helpers)
from tests.ui_demo import DEMO_ID

AS_IS = "Add the command as proposed"
OTHER = "Mark with a ! instead of a *"
PLAIN = {"question": "Should the list get an important mark?", "why": "Every user of the list sees it.",
         "options": [AS_IS, OTHER], "option_effects": ["The crew builds the plan.", "The list shows another mark."],
         "recommendation": AS_IS, "as_proposed": AS_IS}
TITLE = "Approve spec R-9: Add the important command"
BODY = "# R-9 Important command\n\nThe full plan says: add `important NUMBER`."
SIZES = [(390, 844), (1280, 900)]
AGAIN = "The planner changes the plan"


def passed_on(plain):
    """A `decide` for serve: the lead passes the card on with `plain`, as its escalate tool stores it."""
    def decide(conn, made):
        conn.execute("UPDATE approval SET mode = 'lead', title = ? WHERE id = ?", (TITLE, made[0]["id"]))
        conn.execute("INSERT OR REPLACE INTO spec (project_id, item_id, body, status) VALUES (?, 'R-9', ?, 'draft')",
                     (DEMO_ID, BODY))
        conn.commit()
        approvals.escalate(conn, EventBus(), DEMO_ID, made[0]["id"], decider_id=LEAD, note=AS_IS, plain=plain)
    return decide


def opened(browser, base_url, screen, size):
    page = browser.new_page(viewport={"width": size[0], "height": size[1]})
    page.goto(url(base_url, screen) if screen else f"{base_url}/#/p/{DEMO_ID}")
    card = page.locator("article.pass").filter(has_text=re.compile("R-9|important mark"))
    card.first.wait_for()
    page.wait_for_function("document.fonts.status === 'loaded'")
    return page, card.first


def stored(path, aid):
    conn = db.connect(path)
    try:
        return approvals.get(conn, DEMO_ID, aid)
    finally:
        conn.close()


def option(card, text):
    return card.get_by_role("button", name=re.compile("^" + re.escape(text)))


@pytest.mark.parametrize("screen", ["approvals", ""], ids=["passes", "home"])
@pytest.mark.parametrize("size", SIZES, ids=["390", "1280"])
def test_a_spec_card_shows_the_question_and_the_first_option_approves(serve, browser, size, screen):  # noqa: F811
    base_url, path, made = serve([("spec", {"item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, screen, size)
    try:
        text = card.inner_text()
        for part in [TITLE, PLAIN["question"], PLAIN["why"], AS_IS, OTHER, *PLAIN["option_effects"], AGAIN]:
            assert part in text
        assert "(recommended)" in option(card, AS_IS).inner_text()
        assert "(recommended)" not in option(card, OTHER).inner_text()
        assert card.get_by_role("button", name="Approve", exact=True).count() == 0
        assert card.get_by_role("button", name="Ask for changes").count() == 1
        fits(page)
        option(card, AS_IS).click()
        page.wait_for_function("!document.querySelector('article.pass:not(.done) .qopt-btn')")
        assert stored(path, made[0]["id"])["status"] == "approved"
        if screen:  # the decided card still shows the options, as text
            done = page.locator("article.pass.done", has_text=PLAIN["question"])
            done.wait_for()
            assert OTHER in done.inner_text() and done.locator(".qopt-btn").count() == 0
    finally:
        page.close()


@pytest.mark.parametrize("size", SIZES, ids=["390", "1280"])
def test_the_other_option_sends_the_card_back_with_its_words(serve, browser, size):  # noqa: F811
    base_url, path, made = serve([("spec", {"item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", size)
    try:
        option(card, OTHER).click()
        page.wait_for_function("!document.querySelector('article.pass:not(.done) .qopt-btn')")
        got = stored(path, made[0]["id"])
        assert got["status"] == "rejected" and got["decision_note"] == OTHER
    finally:
        page.close()


def test_the_card_opens_the_full_plan(serve, browser):  # noqa: F811
    base_url, _, _ = serve([("spec", {"item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", SIZES[0])
    try:
        card.get_by_role("button", name="Read the full plan").click()
        page.get_by_role("dialog").get_by_text("The full plan says").wait_for()
        fits(page)
    finally:
        page.close()


def test_a_merge_card_shows_the_text_and_keeps_its_buttons(serve, browser):  # noqa: F811
    # as_proposed is not stored for a merge; even if it were, the card's buttons stay
    base_url, _, _ = serve([("merge", {"branch": "task/t", "item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", SIZES[0])
    try:
        text = card.inner_text()
        for part in [PLAIN["question"], AS_IS, OTHER, *PLAIN["option_effects"], "(recommended)"]:
            assert part in text
        assert card.locator(".qopt-btn").count() == 0
        assert card.get_by_role("button", name="Approve", exact=True).count() == 1
        fits(page)
    finally:
        page.close()


@pytest.mark.parametrize("size", SIZES, ids=["390", "1280"])
def test_asking_for_changes_needs_a_note_and_says_who_changes_it(serve, browser, size):  # noqa: F811
    def titled(conn, made):
        conn.execute("UPDATE approval SET title = ? WHERE id = ?", (TITLE, made[0]["id"]))
        conn.commit()

    base_url, path, made = serve([("spec", {"item_id": "R-9"})], decide=titled)
    page, card = opened(browser, base_url, "approvals", size)
    try:
        assert "Why it matters" not in card.inner_text() and card.locator(".qopt").count() == 0
        assert card.get_by_role("button", name="Approve", exact=True).count() == 1
        card.get_by_role("button", name="Ask for changes").click()
        dialog = page.get_by_role("dialog", name="What should change?")
        assert AGAIN in dialog.inner_text() and "asks you again" in dialog.inner_text()
        send = dialog.get_by_role("button", name="Send", exact=True)
        assert send.is_disabled()
        dialog.get_by_label("Note").fill("Use another mark")
        send.click()
        dialog.wait_for(state="detached")
        page.wait_for_function("!document.querySelector('article.pass:not(.done) .acts')")
        assert stored(path, made[0]["id"])["status"] == "rejected"
    finally:
        page.close()


def test_a_proposal_in_the_inbox_shows_the_leads_question(serve, browser):  # noqa: F811
    plain = {k: v for k, v in PLAIN.items() if k != "as_proposed"}
    base_url, _, _ = serve([("proposal", {"title": "Add a mark", "why": "People asked."})], decide=passed_on(plain))
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(url(base_url, "inbox"))
        card = page.locator('article[aria-label^="Proposal:"]').first
        card.wait_for()
        text = card.inner_text()
        for part in [PLAIN["question"], PLAIN["why"], AS_IS, OTHER, *PLAIN["option_effects"], "(recommended)"]:
            assert part in text
        assert card.locator(".qopt-btn").count() == 0
        assert card.get_by_role("button", name="Reject").count() == 1  # a rejection ends a proposal
        fits(page)
    finally:
        page.close()


def test_spec_review_asks_for_changes_in_the_same_words(serve, browser):  # noqa: F811
    base_url, path, made = serve([("spec", {"item_id": "R-9"})])
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(url(base_url, "spec-review"))
        assert page.locator("article.spec-review button.btn-no use").get_attribute("href") == "#i-pen"
        page.locator("article.spec-review").get_by_role("button", name="Ask for changes").click()
        dialog = page.get_by_role("dialog", name="What should change?")
        assert AGAIN in dialog.inner_text()
        dialog.get_by_label("Note").fill("Use another mark")
        dialog.get_by_role("button", name="Send", exact=True).click()
        dialog.wait_for(state="detached")
        page.get_by_text("No specs waiting").wait_for()
        assert stored(path, made[0]["id"])["decision_note"] == "Use another mark"
    finally:
        page.close()


def test_a_spec_card_with_no_approving_option_keeps_approve(serve, browser):  # noqa: F811
    plain = {k: v for k, v in PLAIN.items() if k != "as_proposed"}
    base_url, _, _ = serve([("spec", {"item_id": "R-9"})], decide=passed_on(plain))
    page, card = opened(browser, base_url, "approvals", SIZES[0])
    try:
        assert card.locator(".qopt-btn").count() == 0
        assert card.get_by_role("button", name="Approve", exact=True).count() == 1
    finally:
        page.close()


LEAD_MAY = "The lead agent may approve the new version for you."
WORDS = [
    ("scenarios", "spec", {"item_id": "R-9", "kind": "scenarios"}, None,
     "The PO agent changes the scenarios and asks you again."),
    ("autonomous", "spec", {"item_id": "R-9"}, "autonomous", f"The planner changes the plan. {LEAD_MAY}"),
    ("discovery", "phase", {"phase_id": "discovery"}, None,
     "The analyst and the architect change the documents and ask you again."),
    ("design", "phase", {"phase_id": "discovery", "as_design": True}, None, ""),
    ("github-main", "merge", {"github_main": "a" * 40, "branch": "main"}, None, ""),
    ("risky", "risky", {"action": "delete"}, None, ""),
    ("merge-no-task", "merge", {"branch": "task/t", "no_task": True}, None, ""),
    ("gate-for-lead", "spec", {"item_id": "R-9", "for_lead": True}, None, f"The planner changes the plan. {LEAD_MAY}"),
    ("spec-review-gate-for-lead", "spec", {"item_id": "R-9", "for_lead": True, "on": "spec-review"}, None,
     f"The planner changes the plan. {LEAD_MAY}"),
]


@pytest.mark.parametrize("gate, payload, autonomy, says", [w[1:] for w in WORDS], ids=[w[0] for w in WORDS])
def test_each_card_asks_for_changes_only_where_the_work_comes_back(serve, browser, gate, payload, autonomy,  # noqa: F811
                                                                   says):
    def arrange(conn, made):
        conn.execute("UPDATE approval SET mode = 'human', configured_mode = 'human', task_id = ?, title = ?"
                     " WHERE id = ?", ("T-2" if gate == "merge" and not payload.get("no_task") else None, TITLE, made[0]["id"]))
        if payload.get("for_lead"):  # the gate is the lead's by setting, and this one was passed to the person
            conn.execute("UPDATE approval SET configured_mode = 'lead' WHERE id = ?", (made[0]["id"],))
        if autonomy:
            conn.execute("UPDATE project SET autonomy = ? WHERE id = ?", (autonomy, DEMO_ID))
        if payload.get("as_design"):  # the demo's design phase is not active, so the card is turned into one here
            conn.execute("UPDATE approval SET payload = json_set(payload, '$.phase_id', 'design') WHERE id = ?",
                         (made[0]["id"],))
        conn.commit()

    base_url, _, _ = serve([(gate, payload)], decide=arrange)
    screen = payload.get("on", "approvals")
    if screen == "approvals":
        page, card = opened(browser, base_url, screen, SIZES[1])
    else:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(url(base_url, screen))
        card = page.locator("article.spec-review")
    try:
        button = card.get_by_role("button", name="Ask for changes" if says else "Reject")
        assert button.locator("use").get_attribute("href") == ("#i-pen" if says else "#i-x")
        button.click()
        dialog = page.get_by_role("dialog", name="What should change?" if says else "Reject with a note")
        if says:
            assert says in dialog.inner_text()
    finally:
        page.close()


def test_a_spec_card_still_with_the_lead_gives_no_buttons_for_the_options(serve, browser):  # noqa: F811
    def back_to_lead(conn, made):
        passed_on(PLAIN)(conn, made)
        conn.execute("UPDATE approval SET mode = 'lead' WHERE id = ?", (made[0]["id"],))
        conn.commit()

    base_url, _, _ = serve([("spec", {"item_id": "R-9"})], decide=back_to_lead)
    page, card = opened(browser, base_url, "approvals", SIZES[1])
    try:
        assert OTHER in card.inner_text() and card.locator(".qopt-btn").count() == 0
    finally:
        page.close()


def test_a_task_that_gave_up_lists_the_options_once(serve, browser):  # noqa: F811
    base_url, _, _ = serve([("stuck", {"reason": "gave up"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", SIZES[1])
    try:
        assert card.get_by_text(OTHER).count() == 1  # where the answer is picked, and no second list
    finally:
        page.close()


def spec_page(browser, base_url, size):
    page = browser.new_page(viewport={"width": size[0], "height": size[1]})
    page.goto(url(base_url, "spec-review"))
    card = page.locator("article.spec-review")
    card.wait_for()
    return page, card


@pytest.mark.parametrize("pick, status", [(AS_IS, "approved"), (OTHER, "rejected")], ids=["as-proposed", "other"])
def test_spec_review_shows_the_question_and_decides_by_the_options(serve, browser, pick, status):  # noqa: F811
    base_url, path, made = serve([("spec", {"item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = spec_page(browser, base_url, SIZES[0])
    try:
        for part in [PLAIN["question"], PLAIN["why"], *PLAIN["option_effects"]]:
            assert part in card.inner_text()
        assert card.get_by_role("button", name="Approve", exact=True).count() == 0
        fits(page)
        option(card, pick).click()
        page.get_by_text("No specs waiting").wait_for()
        row = stored(path, made[0]["id"])
        assert row["status"] == status
        assert row["decision_note"] == (OTHER if status == "rejected" else None)
    finally:
        page.close()


def test_a_scenarios_card_does_not_offer_the_spec_as_the_full_plan(serve, browser):  # noqa: F811
    base_url, _, _ = serve([("spec", {"item_id": "R-9", "kind": "scenarios"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", SIZES[1])
    try:
        assert OTHER in card.inner_text()  # the options are on the card, the link to the spec is not
        assert card.get_by_role("button", name="Read the full plan").count() == 0
    finally:
        page.close()


def test_the_recommended_option_does_not_approve_when_it_asks_for_a_change(serve, browser):  # noqa: F811
    base_url, path, made = serve([("spec", {"item_id": "R-9"})],
                                 decide=passed_on(PLAIN | {"recommendation": OTHER}))
    page, card = opened(browser, base_url, "approvals", SIZES[1])
    try:
        option(card, OTHER).click()
        page.wait_for_function("!document.querySelector('article.pass:not(.done) .qopt-btn')")
        assert stored(path, made[0]["id"])["status"] == "rejected"
    finally:
        page.close()


def test_the_options_wait_while_remember_has_no_text(serve, browser):  # noqa: F811
    base_url, _, _ = serve([("spec", {"item_id": "R-9"})], decide=passed_on(PLAIN))
    page, card = opened(browser, base_url, "approvals", SIZES[1])
    try:
        card.get_by_text("Remember: answer matching gates").click()
        card.get_by_label("Covers").fill("")
        assert option(card, AS_IS).is_disabled() and option(card, OTHER).is_disabled()
    finally:
        page.close()


@pytest.mark.parametrize("why", ["with-the-lead", "no-approving-option"])
def test_spec_review_keeps_approve_where_the_options_do_not_decide(serve, browser, why):  # noqa: F811
    def arrange(conn, made):
        plain = PLAIN if why == "with-the-lead" else {k: v for k, v in PLAIN.items() if k != "as_proposed"}
        passed_on(plain)(conn, made)
        if why == "with-the-lead":
            conn.execute("UPDATE approval SET mode = 'lead' WHERE id = ?", (made[0]["id"],))
            conn.commit()

    base_url, _, _ = serve([("spec", {"item_id": "R-9"})], decide=arrange)
    page, card = spec_page(browser, base_url, SIZES[1])
    try:
        assert OTHER in card.inner_text() and card.locator(".qopt-btn").count() == 0
        assert card.get_by_role("button", name="Approve", exact=True).count() == 1
    finally:
        page.close()


def test_a_milestone_proposal_in_the_inbox_asks_for_changes_with_a_pencil(serve, browser):  # noqa: F811
    def round_card(conn, made):
        conn.execute("UPDATE approval SET payload = json_set(payload, '$.milestone_round', json('{\"number\": 1}'))"
                     " WHERE id = ?", (made[0]["id"],))
        conn.commit()

    base_url, _, _ = serve([("proposal", {"title": "Add a mark", "why": "People asked."})], decide=round_card)
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(url(base_url, "inbox"))
        button = page.locator('article[aria-label^="Proposal:"]').first.get_by_role("button", name="Ask for changes")
        assert button.locator("use").get_attribute("href") == "#i-pen"
    finally:
        page.close()
