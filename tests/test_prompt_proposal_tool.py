"""The tool an agent proposes a prompt change with, on a live run: what it answers, and who can call it. The screen is in
test_ui_prompt_proposal.py."""

import asyncio

import pytest

from moshpit.flow.gitio import REPO_LOCK
from moshpit.workers.mcp import build_tools
from tests.test_prompt_edit import api, sent_prompt  # noqa: F401
from tests.test_prompt_proposal import set_gate
from tests.waiting import until

WORKER = "A-05"


def run_tools(client):
    return client.options.mcp_servers["moshpit"]["tools"]


class OnLoop:
    """`portal.call` for a server that runs in a thread of its own, as in a UI test: run on that server's loop."""

    def __init__(self, loop):
        assert loop is not None, "the app's loop is known only after its first background step"
        self.loop = loop

    def call(self, fn, *args):
        return asyncio.run_coroutine_threadsafe(fn(*args), self.loop).result(timeout=30)


def caller(client, portal, lead=False):
    """The propose tool of a live run, as its agent calls it: gives the text and whether it is an error."""
    found = {t.name: t for t in build_tools(run_tools(client), lead, "lead" if lead else "backend-dev")}["moshpit_propose_prompt"]

    def call(text, reason="two bugs came back", kind="role", id="backend-dev"):
        out = portal.call(found.handler, {"kind": kind, "id": id, "text": text, "reason": reason})
        return out["content"][0]["text"], bool(out.get("is_error"))
    return call


def test_the_agent_hears_who_decides_and_why_a_proposal_is_refused(api):  # noqa: F811
    set_gate(api, "auto")
    sent_prompt(api, WORKER)
    call = caller(api.sdk.clients[-1], api.portal)
    said, error = call("New text.")
    assert not error and "lead" in said and "Nothing has changed yet" in said
    for kw, word in (({"text": "Again."}, "AP-1"), ({"text": "x", "id": "reviewer"}, "tell the lead"),
                     ({"text": "a\u200bb", "kind": "agent", "id": WORKER}, "U+200B")):
        said, error = call(**kw)
        assert error and word in said, said


def test_the_lead_can_propose_for_the_source_fetcher_but_the_fetcher_cannot(api):  # noqa: F811
    assert api.post("/v1/projects/demo/lead", json={}).status_code == 201
    until(lambda: api.sdk.clients, "the lead client")
    call = caller(api.sdk.clients[-1], api.portal, lead=True)
    said, error = call("Read one page at a time.", id="fetcher")
    assert not error and "human" in said, said


def test_a_proposal_that_waits_for_the_repo_does_not_stop_the_other_runs(api):  # noqa: F811
    sent_prompt(api, WORKER)
    run = run_tools(api.sdk.clients[-1])
    order = []

    async def propose():
        order.append((await run.propose_prompt("role", "backend-dev", "New text.", "why"))[:4])

    async def another_run():
        order.append("other")
        REPO_LOCK.release()  # only now can the proposal go on

    async def both():
        REPO_LOCK.acquire()  # the lock belongs to the thread that takes it: the loop's, which also releases it
        await asyncio.wait_for(asyncio.gather(propose(), another_run()), 30)
    api.portal.call(both)
    assert order == ["other", "AP-1"]


@pytest.mark.parametrize("missing", ["kind", "id", "text", "reason"])
def test_a_call_without_a_field_is_an_error_the_agent_can_read(api, missing):  # noqa: F811
    sent_prompt(api, WORKER)
    run = run_tools(api.sdk.clients[-1])
    t = {x.name: x for x in build_tools(run, False, "backend-dev")}["moshpit_propose_prompt"]
    args = {"kind": "role", "id": "backend-dev", "text": "New.", "reason": "why"}
    del args[missing]
    out = api.portal.call(t.handler, args)
    assert out["is_error"] and missing in out["content"][0]["text"]
