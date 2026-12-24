"""An agent proposes a prompt change with its tool, a person sees all of it and decides, and the next run gets the text.
On a phone and on a desktop, on the real server with a fake agent SDK."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from moshpit.flow.gitio import REPO_LOCK
from moshpit.workers.mcp import build_tools
from tests.conftest import run_git
from tests.test_ui_prompt_edit import ROLE_FILE, browser, page, site  # noqa: F401
from tests.waiting import until

PROMPT = "/v1/projects/demo/prompts/role/backend-dev"
WORKER = "A-05"


def answer(tool, args):
    """In its own thread: playwright keeps an event loop in this one."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(lambda: asyncio.run(tool.handler(args))).result(timeout=30)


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
    run = site.sdk.clients[-1].options.mcp_servers["moshpit"]["tools"]
    found = {t.name: t for t in build_tools(run, lead, "lead" if lead else "backend-dev")}["moshpit_propose_prompt"]

    def call(text, reason="two bugs came back", kind="role", id="backend-dev"):
        out = answer(found, {"kind": kind, "id": id, "text": text, "reason": reason})
        return out["content"][0]["text"], bool(out.get("is_error"))
    return call


def now(site):  # noqa: F811
    return site.http.get(PROMPT).json()


def card(page, site, title="Prompt change: role backend-dev"):  # noqa: F811
    page.goto(f"{site.url}/#/p/demo/approvals")
    return page.locator("article.pass", has_text=title).first


def fits(page, c):  # noqa: F811
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") \
        and c.locator("pre.diff").evaluate("d => d.scrollWidth <= d.clientWidth")


def test_a_person_sees_the_whole_change_and_approves_it(site, page):  # noqa: F811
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


def test_a_rejected_change_changes_nothing(site, page):  # noqa: F811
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


def test_a_change_applied_without_a_person_is_shown_and_undone(site, page):  # noqa: F811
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


def test_the_agent_hears_who_decides_and_why_a_proposal_is_refused(site):  # noqa: F811
    set_gate(site, "auto")
    call = tool(site)
    said, error = call("New text.")
    assert not error and "lead" in said and "Nothing has changed yet" in said
    for kw, word in (({"text": "Again."}, "AP-1"), ({"text": "x", "id": "reviewer"}, "tell the lead"),
                     ({"text": "a\u200bb", "kind": "agent", "id": WORKER}, "U+200B")):
        said, error = call(**kw)
        assert error and word in said, said


def test_the_lead_can_propose_for_the_source_fetcher_but_the_fetcher_cannot(site):  # noqa: F811
    call = tool(site, lead=True)
    said, error = call("Read one page at a time.", id="fetcher")
    assert not error and "human" in said, said


def test_a_proposal_that_waits_for_the_repo_does_not_stop_the_other_runs(site):  # noqa: F811
    site.next_prompt(WORKER)
    run = site.sdk.clients[-1].options.mcp_servers["moshpit"]["tools"]
    order = []

    async def propose():
        order.append((await run.propose_prompt("role", "backend-dev", "New text.", "why"))[:4])

    async def another_run():
        order.append("other")
        REPO_LOCK.release()  # only now can the proposal go on

    async def both():
        await asyncio.wait_for(asyncio.gather(propose(), another_run()), 30)
    with ThreadPoolExecutor(1) as pool:  # the lock belongs to the thread that takes it
        pool.submit(lambda: (REPO_LOCK.acquire(), asyncio.run(both()))).result(timeout=60)
    assert order == ["other", "AP-1"]


@pytest.mark.parametrize("missing", ["kind", "id", "text", "reason"])
def test_a_call_without_a_field_is_an_error_the_agent_can_read(site, missing):  # noqa: F811
    site.next_prompt(WORKER)
    run = site.sdk.clients[-1].options.mcp_servers["moshpit"]["tools"]
    t = {x.name: x for x in build_tools(run, False, "backend-dev")}["moshpit_propose_prompt"]
    args = {"kind": "role", "id": "backend-dev", "text": "New.", "reason": "why"}
    del args[missing]
    assert answer(t, args)["is_error"]
