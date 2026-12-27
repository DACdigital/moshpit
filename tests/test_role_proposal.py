"""The lead proposes a role: the tool, the `role` gate, who may decide it and what a decision does.

Goes through the app, so these modules are named here for tools/select_tests.py: moshpit.flow.service,
moshpit.gates.routes, moshpit.runs.manager, moshpit.workers.mcp.

The project is a real git repository in a temporary folder."""

import pytest

from moshpit.workers.mcp import build_tools
from tests.raised_gates import open_gate
from tests.test_prompt_edit import api, refused  # noqa: F401
from tests.test_prompt_proposal import as_agent, decide, denied, set_gate, status
from tests.test_prompt_proposal_tool import run_tools
from tests.test_role_edit import FILE, LEAD, ROLE, state
from tests.waiting import until


def propose(api, agent=LEAD, **fields):  # noqa: F811
    return api.app.state.flow.propose_role("demo", agent, None, {**ROLE, **fields})


def make_agent(api):  # noqa: F811
    return api.post("/v1/projects/demo/agents", json={"stage_name": "Quill", "role": "scribe"}).status_code


def lead_tool(api):  # noqa: F811
    assert api.post("/v1/projects/demo/lead", json={}).status_code == 201
    until(lambda: api.sdk.clients, "the lead client")
    tool = {t.name: t for t in build_tools(run_tools(api.sdk.clients[-1]), True, "lead")}["moshpit_propose_role"]

    def call(**fields):
        out = api.portal.call(tool.handler, {"role": {**ROLE, **fields}})
        return out["content"][0]["text"], bool(out.get("is_error"))
    return call


@pytest.mark.parametrize("outcome", ["approve", "reject"])
def test_the_person_decides_and_the_lead_hears_it(api, outcome):  # noqa: F811
    before = state(api)
    said, error = lead_tool(api)()
    assert not error and "AP-1 waits for the human" in said and state(api) == before
    assert decide(api, {"id": "AP-1"}, outcome).status_code == 200
    word = {"approve": "approved", "reject": "rejected"}[outcome]
    until(lambda: any(f"the role scribe was {word}" in q for c in api.sdk.clients for q in c.prompts), "the message")
    assert make_agent(api) == (201 if outcome == "approve" else 422)
    if outcome == "reject":
        assert state(api) == before and not (api.repo / FILE).exists()


def test_only_the_lead_has_the_tool(api):  # noqa: F811
    assert api.post("/v1/projects/demo/tasks", json={"title": "x"}).status_code == 201
    assert api.post("/v1/projects/demo/runs", json={"agent_id": "A-05", "task_id": "T-1"}).status_code == 201
    until(lambda: api.sdk.clients, "the worker client")
    tool = {t.name: t for t in build_tools(run_tools(api.sdk.clients[-1]), True, "lead")}["moshpit_propose_role"]
    out = api.portal.call(tool.handler, {"role": ROLE})
    assert out["is_error"] and "lead" in out["content"][0]["text"]


def test_an_auto_rule_saves_a_role_within_the_limits_at_once(api):  # noqa: F811
    set_gate(api, "auto", "autonomous")
    said, error = lead_tool(api)()
    assert not error and "saved" in said and make_agent(api) == 201
    refused(api.post("/v1/projects/demo/approvals/AP-1/reverse", json={}), 409, "NOT_REVERSIBLE")


@pytest.mark.parametrize("mode,autonomy", [("auto", "autonomous"), ("human", "autonomous"), ("lead", "supervised")])
def test_more_rights_wait_for_a_person_in_every_mode(api, mode, autonomy):  # noqa: F811
    set_gate(api, mode, autonomy)
    before = state(api)
    a = propose(api, mode="build")
    assert (a["status"], a["mode"]) == ("open", "human") and state(api) == before
    for kind, by in (("lead", LEAD), ("mcp", "outside")):
        denied(lambda: as_agent(api, a, kind=kind, by=by), 403, "HUMAN_ONLY")
    assert decide(api, a).status_code == 200 and make_agent(api) == 201


def test_an_autonomous_project_with_no_rule_refuses_the_leads_proposal(api):  # noqa: F811
    set_gate(api, "human", "autonomous")
    before = state(api)
    denied(lambda: propose(api), 403, "ROLE_REFUSED")
    assert state(api) == before and api.get("/v1/projects/demo/approvals").json()["items"] == []


def test_an_approval_needs_the_ui_and_an_unchanged_file(api):  # noqa: F811
    a = propose(api)
    denied(lambda: propose(api), 409, "DUPLICATE_GATE")
    denied(lambda: as_agent(api, a, kind="mcp", by="outside"), 403, "HUMAN_ONLY")
    own = dict(api.headers)
    del api.headers["origin"], api.headers["sec-fetch-site"]  # a program that is no browser
    refused(decide(api, a), 403, "FOREIGN_ORIGIN")
    api.headers.update(own)
    (api.repo / FILE).write_text("changed by hand\n")
    refused(decide(api, a), 409, "ROLE_UNCOMMITTED")
    assert status(api, a) == "open" and make_agent(api) == 422


def test_a_caller_cannot_put_a_role_into_a_payload(api):  # noqa: F811
    a = open_gate(api.app, "role", "x", payload={"new_role": {"id": "scribe"}})
    before = state(api)
    assert "new_role" not in a["payload"] and decide(api, a).status_code == 200 and state(api) == before
