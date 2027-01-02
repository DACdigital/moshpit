import asyncio

import pytest

from moshpit.workers.mcp import build_server, build_tools
from tests.tool_helpers import tool_names


class Recorder:
    lead_findings = True  # the setting is on, so every tool the lead may use is built
    scenario_changes = True  # likewise

    def __init__(self):
        self.calls = []

    async def status(self, text):
        self.calls.append(("status", text))
        return "ok"

    async def ask(self, question, options, recommendation, kind=None, *, why=None, option_effects=None):
        self.calls.append(("ask", question, options, recommendation, kind))
        return "answer"

    async def ask_po(self, question, context, options, recommendation, blocking, kind=None, *, why=None,
                     option_effects=None):
        self.calls.append(("ask_po", question, context, options, recommendation, blocking, kind))
        return "recorded"

    async def answer(self, approval_id, answer, reason):
        self.calls.append(("answer", approval_id, answer, reason))
        return "answered"

    async def handoff(self, note):
        if not note.strip():
            raise ValueError("the note is empty")
        self.calls.append(("handoff", note))
        return "saved"

    async def done(self, summary, commits, findings=None, evidence=None):
        self.calls.append(("done", summary, commits))
        return "done"

    async def decide(self, approval_id, decision, reason, inside_scope=None, to_person=False, until=None):
        self.calls.append(("decide", approval_id, decision, reason))
        return "decided"

    async def escalate(self, approval_id, recommendation, *, plain=None):
        self.calls.append(("escalate", approval_id, recommendation))
        return "escalated"

    async def propose_prompt(self, kind, id, text, reason):
        self.calls.append(("propose_prompt", kind, id, text, reason))
        return "raised"

    async def propose_role(self, role):
        self.calls.append(("propose_role", role))
        return "proposed"


def by_name(tools):
    return {t.name: t for t in tools}


def test_the_roadmap_draft_tool_passes_the_object_on_and_survives_a_missing_one():
    from moshpit.workers.mcp import ALL_NAMES

    assert "roadmap_draft_write" in ALL_NAMES  # the worker only lets a tool through that is listed here

    class Draft(Recorder):
        async def roadmap_draft_write(self, draft):
            self.calls.append(("roadmap_draft_write", draft))
            return "saved"

    rec = Draft()
    t = by_name(build_tools(rec, False, "architect"))["moshpit_roadmap_draft_write"]
    out = asyncio.run(t.handler({"draft": {"phases": []}}))
    assert out["content"][0]["text"] == "saved" and rec.calls == [("roadmap_draft_write", {"phases": []})]
    out = asyncio.run(t.handler({}))  # the model sent no draft: the run gets None and answers, the session lives
    assert rec.calls[-1] == ("roadmap_draft_write", None)


def test_the_review_tool_offers_rework_and_passes_it_on():
    class Reviews(Recorder):
        async def review_report(self, verdict, summary, findings, rework):
            self.calls.append(rework)
            return "ok"

    rec = Reviews()
    t = by_name(build_tools(rec, False, "reviewer"))["moshpit_review_report"]
    assert t.input_schema["properties"]["rework"]["type"] == "boolean" and "rework" not in t.input_schema["required"]
    for extra in ({"rework": True}, {}):
        asyncio.run(t.handler({"verdict": "changes", "summary": "s", **extra}))
    assert rec.calls == [True, None]


# What the run server offers, written out: a tool added or dropped for a worker or the lead must change this file.
EVERY_WORKER = {"moshpit_status", "moshpit_ask", "moshpit_ask_po", "moshpit_handoff", "moshpit_done",
                "moshpit_html_text", "moshpit_propose_prompt", "moshpit_ask_batch"}
LEAD_ONLY = {"moshpit_decide", "moshpit_escalate", "moshpit_propose_role", "moshpit_verdict_write", "moshpit_answer",
             "moshpit_brief_amend", "moshpit_replan", "moshpit_proposal_applied", "moshpit_retry_review",
             "moshpit_task_restart", "moshpit_tests_send_back", "moshpit_scenario_change", "moshpit_findings_list", "moshpit_finding_drop",
             "moshpit_approval_read", "moshpit_chat_answer", "moshpit_chat_propose", "moshpit_send_to_builder",
             "moshpit_directions_write", "moshpit_start_milestone"}


@pytest.mark.parametrize("role, own", [(None, set()), ("backend-dev", {"moshpit_add_dependency"})])
def test_a_worker_and_a_lead_are_offered_exactly_their_tools(role, own):
    assert set(by_name(build_tools(Recorder(), False, role))) == EVERY_WORKER | own
    assert set(by_name(build_tools(Recorder(), True, role))) == EVERY_WORKER | own | LEAD_ONLY


@pytest.mark.parametrize("role", ["analyst", "architect", "designer", "planner", "reviewer", "po-agent", "fetcher",
                                  "advisor", "frontend-dev", "agentic-engineer", "qa", "devops", "docs-writer",
                                  "test-agent"])
def test_no_worker_role_is_offered_a_lead_tool(role):
    assert not LEAD_ONLY & set(by_name(build_tools(Recorder(), False, role)))


def test_tools_call_the_run_and_return_text():
    rec = Recorder()
    t = by_name(build_tools(rec, lead=True))

    async def go():
        out = [
            await t["moshpit_status"].handler({"text": "hi"}),
            await t["moshpit_ask"].handler({"question": "q?"}),
            await t["moshpit_ask"].handler({"question": "q?", "options": ["a"], "recommendation": "a"}),
            await t["moshpit_done"].handler({"summary": "s"}),
            await t["moshpit_done"].handler({"summary": "s", "commits": ["c1"]}),
            await t["moshpit_decide"].handler({"approval_id": "AP-1", "decision": "approve", "reason": "ok"}),
            await t["moshpit_escalate"].handler({"approval_id": "AP-1", "recommendation": "ask"}),
            await t["moshpit_propose_role"].handler({"role": {"id": "x"}}),
            await t["moshpit_handoff"].handler({"note": "n"}),
        ]
        return out

    out = asyncio.run(go())
    assert [o["content"][0]["text"] for o in out] == ["ok", "answer", "answer", "done", "done", "decided",
                                                      "escalated", "proposed", "saved"]
    assert rec.calls[1] == ("ask", "q?", [], None, None) and rec.calls[2] == ("ask", "q?", ["a"], "a", None)
    assert rec.calls[4] == ("done", "s", ["c1"])


def test_tool_errors_do_not_raise():
    t = by_name(build_tools(Recorder()))
    out = asyncio.run(t["moshpit_handoff"].handler({"note": " "}))
    assert out["is_error"] is True and "empty" in out["content"][0]["text"]


def test_build_server_is_an_sdk_server_named_moshpit():
    cfg = build_server(Recorder(), lead=False)
    assert cfg["type"] == "sdk" and cfg["name"] == "moshpit"


def test_discovery_tools_are_routed_by_role():
    analyst, architect = tool_names(False, "analyst"), tool_names(False, "architect")
    base = {"moshpit_status", "moshpit_ask", "moshpit_ask_po", "moshpit_handoff", "moshpit_done", "moshpit_html_text",
            "moshpit_propose_prompt", "moshpit_ask_batch"}
    assert "moshpit_ask_po" not in tool_names(False, "fetcher")              # the fetcher never asks the PO
    assert "moshpit_answer" in tool_names(True, "lead") and "moshpit_answer" not in analyst
    assert set(analyst) == base | {"moshpit_brief_update", "moshpit_discovery_ready", "moshpit_challenge_write",
                                   "moshpit_change_write"}
    assert set(architect) == base | {"moshpit_architecture_update", "moshpit_estimate_write", "moshpit_discovery_ready",
                                     "moshpit_challenge_write", "moshpit_feasibility_write",
                                     "moshpit_roadmap_draft_write", "moshpit_change_write"}
    for role in ("designer", "planner", "reviewer", "po-agent", "fetcher", "advisor", "backend-dev", None):
        assert "moshpit_change_write" not in tool_names(False, role)
    assert "moshpit_verdict_write" in tool_names(True, "lead") and "moshpit_verdict_write" not in analyst + architect
    for role in ("designer", "planner", "reviewer", "backend-dev", None):
        names = tool_names(False, role)
        assert not {"moshpit_estimate_write", "moshpit_discovery_ready", "moshpit_challenge_write",
                    "moshpit_architecture_update", "moshpit_verdict_write"} & set(names)
    for role in ("analyst", "designer", "planner", "reviewer", "po-agent", "fetcher", "advisor", "backend-dev", "qa", None):
        assert "moshpit_roadmap_draft_write" not in tool_names(False, role)
    assert "moshpit_roadmap_draft_write" not in tool_names(True, "lead")
    assert sorted(by_name(build_tools(Recorder(), False, "architect"))) == sorted(architect)
    assert sorted(by_name(build_tools(Recorder(), True, "lead"))) == sorted(tool_names(True, "lead"))
    assert "moshpit_intake" not in " ".join(analyst) and "moshpit_brief_update" not in architect


def test_every_agent_but_the_source_fetcher_can_propose_a_prompt_change():
    """The fetcher reads pages anybody can write: such a page must not get a change into a prompt."""
    for lead, role in [(True, "lead"), *((False, r) for r in ("analyst", "designer", "reviewer", "backend-dev", "advisor", None))]:
        rec = Recorder()
        tool = by_name(build_tools(rec, lead, role))["moshpit_propose_prompt"]
        assert "moshpit_propose_prompt" in tool_names(lead, role)
        out = asyncio.run(tool.handler({"kind": "role", "id": "qa", "text": "Test it.", "reason": "bugs"}))
        assert out["content"][0]["text"] == "raised" and rec.calls == [("propose_prompt", "role", "qa", "Test it.", "bugs")]
    assert "moshpit_propose_prompt" not in tool_names(False, "fetcher")
    assert "moshpit_propose_prompt" not in by_name(build_tools(Recorder(), False, "fetcher"))


def test_ask_po_and_answer_reach_the_run_tools():
    rec = Recorder()
    tools = by_name(build_tools(rec, True, "lead"))
    asyncio.run(tools["moshpit_ask_po"].handler({"question": "Q?", "blocking": True}))
    asyncio.run(tools["moshpit_answer"].handler({"approval_id": "AP-1", "answer": "yes", "reason": "fits the goal"}))
    assert rec.calls == [("ask_po", "Q?", "", [], None, True, None), ("answer", "AP-1", "yes", "fits the goal")]


def test_the_kind_of_a_question_reaches_the_run_tools_and_is_in_the_tool_schema():
    rec = Recorder()
    tools = by_name(build_tools(rec, False, "backend-dev"))
    asyncio.run(tools["moshpit_ask_po"].handler({"question": "Which lib?", "kind": "how"}))
    assert rec.calls[-1][-1] == "how"
    asyncio.run(tools["moshpit_ask"].handler({"question": "Which index?", "kind": "why"}))
    assert rec.calls[-1] == ("ask", "Which index?", [], None, "why")
    assert "kind" in tools["moshpit_ask_po"].input_schema["properties"]
    assert "kind" in tools["moshpit_ask"].input_schema["properties"]
    batch = tools["moshpit_ask_batch"].input_schema["properties"]["questions"]["items"]["properties"]
    assert "kind" in batch
