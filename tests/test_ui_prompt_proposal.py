"""An agent proposes a prompt change with its tool, a person sees all of it and decides, and the next run gets the text.
On a phone and on a desktop, on the real server with a fake agent SDK."""

from moshpit import db
from moshpit.gates import approvals
from tests.conftest import run_git
from tests.test_prompt_proposal_tool import OnLoop, caller
from tests.test_ui_prompt_edit import ROLE_FILE, browser, page, site  # noqa: F401
from tests.waiting import until
from tests.raised_gates import open_gate

PROMPT = "/v1/projects/demo/prompts/role/backend-dev"
WORKER = "A-05"


def set_gate(site, mode):  # noqa: F811
    f = site.repo / ".moshpit" / "gates.yaml"
    f.write_text(f.read_text().replace("role: { mode: human }", f"role: {{ mode: {mode} }}"))
    run_git(site.repo, "commit", "-q", "-m", "gates", "--", ".moshpit/gates.yaml")
    assert site.http.post("/v1/projects/demo/sync").status_code == 200


def tool(site, lead=False):  # noqa: F811
    """The propose tool of a live run, as its agent calls it."""
    before = len(site.sdk.clients)
    if lead:
        r = site.http.post("/v1/projects/demo/lead", json={})
        assert r.status_code < 300, r.text
        until(lambda: len(site.sdk.clients) > before, "the lead client")
    else:
        site.next_prompt(WORKER)
    return caller(site.sdk.clients[-1], OnLoop(site.app.state.flow._loop), lead)


def now(site):  # noqa: F811
    return site.http.get(PROMPT).json()


def card(page, site, title="Prompt change: role backend-dev"):  # noqa: F811
    page.goto(f"{site.url}/#/p/demo/approvals")
    drawn = page.locator("article.pass", has_text=title).first
    drawn.wait_for()  # a cold page on a loaded machine takes longer than the 5 s an assertion waits
    return drawn


def fits(page, c):  # noqa: F811
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") \
        and c.locator("pre.diff").evaluate("d => d.scrollWidth <= d.clientWidth")


def test_see_it_all_and_approve(site, page):  # noqa: F811
    from playwright.sync_api import expect

    old = now(site)["text"]
    rules = [f"Rule {n}: " + "test the edge cases of every change " * 4 for n in range(40)]
    said, error = tool(site)("\n".join(["<b>Test first.</b>", *rules]))
    assert not error and "AP-1" in said and "human" in said, said
    c = card(page, site)
    expect(c).to_contain_text("Prompt change")
    expect(c).to_contain_text("Proposed by Garage Gus (A-05)")
    expect(c).to_contain_text("Why: two bugs came back")
    expect(c).to_contain_text("Goes to Garage Gus (A-05), Second Sue")
    expect(c).to_contain_text("An approval counts from the next run. A run that is live now keeps the old text.")
    expect(c.locator("pre.diff .add")).to_have_count(41)  # all of it, as text, never as HTML
    expect(c.locator("pre.diff .add").first).to_have_text("+<b>Test first.</b>\n")
    expect(c.locator("pre.diff .add").last).to_contain_text("+Rule 39")
    expect(c.locator("pre.diff .del").first).to_contain_text("-You are the backend developer")
    assert fits(page, c)
    # no box that scrolls on its own: a line could hide in it while Approve is in view
    assert c.locator("pre.diff").evaluate("d => d.scrollHeight <= d.clientHeight")
    assert now(site)["text"] == old  # nothing changed yet
    c.get_by_role("button", name="Approve").click()
    expect(c.locator(".verdict")).to_have_text("approved")
    assert "<b>Test first.</b>" in site.next_prompt(site.second)
    expect(c.get_by_role("button", name="Reverse")).to_have_count(0)  # their own decision: the editor goes back

    page.goto(f"{site.url}/#/p/demo/crew")
    page.locator(".crewgrid .card", has_text="Second Sue").click(position={"x": 30, "y": 30})
    page.get_by_role("dialog").get_by_role("button", name="Edit the role text").click()
    expect(page.locator(".versions li").first).to_contain_text("proposed by A-05: two bugs came back")


def test_reject(site, page):  # noqa: F811
    from playwright.sync_api import expect

    old, commits = now(site)["text"], run_git(site.repo, "log", "--format=%H", "--", ROLE_FILE)
    tool(site)("Skip the tests.")
    c = card(page, site)
    c.get_by_role("button", name="Reject").click()
    page.get_by_role("dialog").get_by_role("textbox").fill("keep the tests")
    page.get_by_role("dialog").get_by_role("button", name="Reject").click()
    expect(c.locator(".verdict")).to_have_text("rejected")
    assert now(site)["text"] == old and old in site.next_prompt(site.second)
    assert run_git(site.repo, "log", "--format=%H", "--", ROLE_FILE) == commits


def test_undo_an_automatic_change(site, page):  # noqa: F811
    from playwright.sync_api import expect

    set_gate(site, "auto")
    old = now(site)["text"]
    said, error = tool(site, lead=True)("Text of the lead.")
    assert not error and "applied" in said and now(site)["text"] == "Text of the lead."
    c = card(page, site)
    expect(c.locator(".verdict")).to_have_text("approved")
    expect(c.locator("pre.diff .add")).to_have_text(["+Text of the lead.\n"])
    c.get_by_role("button", name="Reverse").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("The text from before comes back")
    dialog.get_by_role("button", name="Reverse").click()
    expect(c.locator(".verdict")).to_have_text("reversed")
    assert now(site)["text"] == old


def test_where_reverse_is_offered(site, page):  # noqa: F811
    """The server never reverses a person's own decision, and a rejected prompt change wrote nothing to take back."""
    from playwright.sync_api import expect

    set_gate(site, "lead")
    url, propose = "/v1/projects/demo/approvals", tool(site)

    def new_role(name):
        return open_gate(site.app, "role", name, agent_id=WORKER, payload={"role": {"id": "x"}})["id"]

    def lead(aid, outcome):
        with db.connect(site.app.state.db_path) as c:
            approvals.decide(c, site.app.state.bus, "demo", aid, outcome, decider_kind="lead", decider_id="A-01", note="fine")

    def person(aid, outcome):
        assert site.http.post(f"{url}/{aid}/take-over").status_code == 200
        r = site.http.post(f"{url}/{aid}/decide", json={"outcome": outcome, "note": "fine"})
        assert r.status_code == 200, r.text

    def proposed(text):
        said, error = propose(text)
        assert not error, said
        return said.split()[0]
    rows = []
    for who in (lead, person):
        for outcome in ("approve", "reject"):
            title = f"New role, {who.__name__} {outcome}"
            who(new_role(title), outcome)
            rows.append((title, 1 if who is lead else 0))
    lead(proposed("Skip the tests."), "reject")
    rows.append(("Prompt change: role backend-dev", 0))
    for title, buttons in rows:
        c = card(page, site, title)
        expect(c.locator(".verdict")).to_be_visible()
        assert c.get_by_role("button", name="Reverse").count() == buttons, title


def test_gates_screen_text(site, page):  # noqa: F811
    from playwright.sync_api import expect

    page.goto(f"{site.url}/#/p/demo/gates")
    row = page.locator("tr", has_text="New role")
    expect(row).to_contain_text("Automatic also applies the lead's prompt changes for other agents, and new and changed "
                                "roles that get no more tools or budget, with nobody looking first.")
    expect(page.get_by_text("nobody looking first")).to_have_count(1)  # on this gate only
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
