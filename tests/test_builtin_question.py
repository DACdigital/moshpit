"""Claude's own question tool carries no kind of question, so only a person could answer it. In an autonomous project
the call is handed back and the agent asks with moshpit_ask, which every role has."""
import asyncio

import pytest

from moshpit.flow.service import FlowService
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.workers import mcp
from tests.fakes import init_msg, result_msg
from tests.test_lead import env  # noqa: F401  (a fixture, with the real gate)

QUESTION = {"questions": [{"question": "which?", "options": [{"label": "a"}, {"label": "b"}]}]}
ROLES = ["backend-dev", "tech-lead", "reviewer", "planner", "advisor"]


def waiting(env) -> list:
    return env.q("SELECT mode, status, gate FROM approval WHERE project_id = 'demo' AND status = 'open'")


def agent_of(env, role: str) -> str:
    return env.q("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = ?", role)[0]["id"]


def asked(env, role: str, *, first: str, then: str | None = None) -> list:
    """An agent of `role` calls the built-in tool; with `then` the mode changes during the run and it calls again."""
    set_autonomy(env.conn, env.bus, "demo", first, actor_id="t")
    said: list = []

    async def behavior(client, text):
        yield init_msg()
        said.append(await client.call_tool_gate("AskUserQuestion", QUESTION))
        if then:
            set_autonomy(env.conn, env.bus, "demo", then, actor_id="t")
            said.append(await client.call_tool_gate("AskUserQuestion", QUESTION))
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        if role == "tech-lead":
            await env.mgr.start_lead("demo", prompt="lead it")
        elif role in ("backend-dev", "reviewer"):  # they work on a task
            await env.mgr.start_run("demo", agent_of(env, role), env.task())
        else:
            await env.mgr.start_phase_run("demo", agent_of(env, role), "look at it")
        if first == "supervised":
            await env.until(lambda: waiting(env))
            aid = env.q("SELECT id FROM approval WHERE project_id = 'demo'")[0]["id"]
            approvals.decide(env.conn, env.bus, "demo", aid, "answer", decider_kind="human", decider_id="t",
                             answer="b")
        await env.until(lambda: len(said) == (2 if then else 1))
        await env.mgr.stop_all()

    asyncio.run(go())
    return said


@pytest.mark.parametrize("role", ROLES)
def test_in_autonomous_mode_the_call_comes_back_and_nothing_waits_for_a_person(env, role):
    (said,) = asked(env, role, first="autonomous")
    assert "Use moshpit_ask with a kind" in said.message
    assert waiting(env) == []


def test_in_supervised_mode_the_question_still_reaches_the_person(env):
    set_autonomy(env.conn, env.bus, "demo", "supervised", actor_id="t")

    async def behavior(client, text):
        yield init_msg()
        await client.call_tool_gate("AskUserQuestion", QUESTION)
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_run("demo", agent_of(env, "backend-dev"), env.task())
        await env.until(lambda: waiting(env))
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.q("SELECT mode, gate FROM approval WHERE project_id = 'demo'") == [{"mode": "human", "gate": "stuck"}]


def test_the_mode_at_the_time_of_the_call_counts(env):
    set_autonomy(env.conn, env.bus, "demo", "autonomous", actor_id="t")
    said: list = []

    async def behavior(client, text):
        yield init_msg()
        said.append(await client.call_tool_gate("AskUserQuestion", QUESTION))
        set_autonomy(env.conn, env.bus, "demo", "supervised", actor_id="t")
        await client.call_tool_gate("AskUserQuestion", QUESTION)
        yield result_msg()

    env.sdk.behavior = behavior

    async def go():
        await env.mgr.start_run("demo", agent_of(env, "backend-dev"), env.task())
        await env.until(lambda: waiting(env))
        await env.mgr.stop_all()

    asyncio.run(go())
    assert "moshpit_ask" in said[0].message and [a["mode"] for a in waiting(env)] in ([], ["human"])
    assert env.q("SELECT COUNT(*) AS n FROM approval WHERE project_id = 'demo'")[0]["n"] == 1


def test_a_change_to_autonomous_counts_at_the_next_call(env):
    first, second = asked(env, "backend-dev", first="supervised", then="autonomous")
    assert first.updated_input and "moshpit_ask" in second.message and waiting(env) == []


def test_a_mode_that_cannot_be_read_answers_the_call_like_a_gate_error(env, monkeypatch):
    def broken(project_id):
        raise OSError("disk")

    monkeypatch.setattr(env.mgr, "_autonomy", broken)
    (said,) = asked(env, "backend-dev", first="autonomous")
    assert said.message.startswith("gate error: OSError") and waiting(env) == []


def test_the_discovery_chat_does_not_show_a_handed_back_question(env):
    asked(env, "analyst", first="autonomous")
    flow = FlowService(env.db_path, env.bus, lambda: env.mgr, "human")
    kinds = [i.get("type") for i in flow.chat(env.conn, "demo")["items"]]
    assert "question" not in kinds
    assert env.q("SELECT COUNT(*) AS n FROM run_event WHERE project_id = 'demo' AND kind = 'question'")[0]["n"] == 1


@pytest.mark.parametrize("role", ["backend-dev", "tech-lead", "reviewer", "planner", "designer", "advisor", "fetcher"])
def test_every_role_has_the_tool_the_text_names(role):
    names = [t.name for t in mcp.build_tools(None, lead=role == "tech-lead", role_id=role)]
    assert "moshpit_ask" in names
