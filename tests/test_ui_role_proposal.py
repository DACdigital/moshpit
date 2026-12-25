"""A person sees all of a role the lead proposed, and approves it. On a phone and on a desktop, on the real server."""

from tests.test_role_edit import ROLE
from tests.test_ui_prompt_edit import browser, page, site  # noqa: F401
from tests.test_ui_prompt_proposal import card, fits, set_gate


def propose(site, **fields):  # noqa: F811
    return site.app.state.flow.propose_role("demo", "A-01", None, {**ROLE, **fields})


def test_see_the_role_and_approve(site, page):  # noqa: F811
    from playwright.sync_api import expect

    propose(site, mode="build", prompt="<b>Write short notes.</b> " + "and keep them short " * 20)
    c = card(page, site, "New role: scribe")
    expect(c).to_contain_text("Only you can approve this: builds, the proposer only plans.")
    expect(c).to_contain_text("Approve saves .moshpit/roles/scribe.md")
    expect(c.locator("pre.diff")).to_contain_text("+<b>Write short notes.</b>")  # as text, never as HTML
    expect(c.locator("pre.diff")).to_contain_text("+mode: build")
    assert fits(page, c)
    c.get_by_role("button", name="Approve").click()
    expect(c.locator(".verdict")).to_have_text("approved")
    assert (site.repo / ".moshpit" / "roles" / "scribe.md").is_file()


def test_an_automatic_role_has_no_reverse(site, page):  # noqa: F811
    from playwright.sync_api import expect

    set_gate(site, "auto")
    propose(site, id="backend-dev", purpose="Builds.", model="haiku", worker="local")  # a person decides even so
    propose(site)
    c = card(page, site, "New role: scribe")
    expect(c.locator(".verdict")).to_have_text("approved")
    expect(c.get_by_role("button", name="Reverse")).to_have_count(0)
    change = card(page, site, "Change role: backend-dev")
    expect(change).to_contain_text("Role change")
    expect(change).to_contain_text("changes the model from sonnet to haiku")
    expect(change).to_contain_text("changes the worker type from claude to local: project text then goes to the local model")
    expect(change).to_contain_text("A run that is live now keeps the old rights until its next session.")
    expect(change).to_contain_text("comments in them are lost")
    expect(c).not_to_contain_text("keeps the old rights")  # a new role has no run yet
