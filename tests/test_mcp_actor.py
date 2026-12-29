"""What an outside agent does over the control MCP is booked as its own act, never as a person's."""

import threading
from contextvars import copy_context
from functools import partial

import pytest

from moshpit import audit
from moshpit.flow import retry
from tests.test_control_mcp import Mcp, mc, raise_human_gate  # noqa: F401  (mc is a fixture)
from tests.waiting import hold_open

READ_ONLY = {"list_projects", "get_project", "discovery_chat", "brief", "roadmap", "inbox", "decisions", "proposals",
             "list_approvals", "get_approval", "status", "queue", "usage", "list_runs", "run_log", "audit"}


def newest(f):
    return f.sql("SELECT COALESCE(MAX(id), 0) AS id FROM audit_event")[0]["id"]


def rows(f, after):
    return f.sql("SELECT action, actor_type, actor_id, detail FROM audit_event WHERE id > ? ORDER BY id", after)


@pytest.fixture
def hanging(mc):  # noqa: F811
    f, release = mc[0], threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = held
    yield f
    release.set()


def live_run(f):
    f.ok(f.post("/discovery/messages", {"text": "go", "to": "analyst"}), 202)
    return f.until(lambda: f.c.app.state.flow.live_run("demo", "analyst"), "a live run")


def create_project(f, tmp_path):
    return {"name": "Second", "repo_path": str(tmp_path / "second"), "create_repo": True, "first_message": "A tiny tool.",
            "sources": [{"kind": "text", "text": "one"}]}


def decide(f, tmp_path):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET mcp_can_decide = 1")
        c.commit()
    return {"project_id": "demo", "approval_id": raise_human_gate(f)["id"], "outcome": "reject", "reason": "no"}


def resume_run(f, tmp_path):
    run = live_run(f)
    mgr = f.c.app.state.runs  # moshpit's own stop holds nothing: an outside agent may resume
    f.c.portal.call(partial(mgr.stop, "demo", run, by_moshpit=True))
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "analyst"), "stopped")
    return {"project_id": "demo", "run_id": run}


CHANGING = {
    "create_project": create_project,
    "discovery_post": lambda f, t: {"project_id": "demo", "text": "go", "to": "analyst"},
    "add_sources": lambda f, t: {"project_id": "demo", "text_sources": ["one"]},
    "draft_answer": lambda f, t: {"project_id": "demo", "text": "Blue.", "approval_id": raise_human_gate(
        f, "question", {"blocking": True, "question": "Which colour?"})["id"]},
    "decide": decide,
    "stop_run": lambda f, t: {"project_id": "demo", "run_id": live_run(f)},
    "resume_run": resume_run,
    "kill_the_amps": lambda f, t: (live_run(f), {})[1],
}


def test_every_control_tool_is_in_the_table(mc):  # noqa: F811
    served = {t["name"] for t in mc[1].raw("tools/list").json()["result"]["tools"]}
    assert served == READ_ONLY | set(CHANGING), "a new tool: list it as read-only, or add the call that changes"


@pytest.mark.parametrize("tool", CHANGING)
def test_no_row_of_an_outside_agents_call_is_a_persons(hanging, tmp_path, tool):
    f = hanging
    args = CHANGING[tool](f, tmp_path)
    before = newest(f)
    Mcp(f).ok(tool, **args)
    made = rows(f, before)
    assert any((r["actor_type"], r["actor_id"]) == ("mcp", "orchestrator") for r in made)
    assert [(r["action"], r["actor_id"]) for r in made if r["actor_type"] == "human"] == []


def test_the_caller_name_is_cleaned_in_every_row(mc):  # noqa: F811
    f = mc[0]
    before = newest(f)
    Mcp(f, caller="bot\t" + "x" * 500).ok("add_sources", project_id="demo", text_sources=["one"])
    made = rows(f, before)
    names = {(r["actor_type"], r["actor_id"]) for r in made}
    assert len(made) > 1 and len(names) == 1
    kind, name = names.pop()
    assert kind == "mcp" and name.startswith("bot x") and len(name) == 80


def test_a_persons_own_call_stays_a_persons(mc):  # noqa: F811
    f, m = mc
    m.ok("add_sources", project_id="demo", text_sources=["one"])  # the mark does not stay behind
    before = newest(f)
    f.ok(f.post("/discovery/messages", {"text": "go", "to": "analyst"}), 202)
    assert [r["actor_type"] for r in rows(f, before) if r["action"] == "sent discovery message"] == ["human"]


@pytest.mark.parametrize("outer", ["decision", "caller"])
def test_an_outside_call_inside_a_decision_keeps_the_approver(mc, outer):  # noqa: F811
    f = mc[0]
    marks = [audit.approved("mcp", "bot"), audit.outside("bot")]
    first, second = marks if outer == "decision" else marks[::-1]
    before = newest(f)
    with f.c.app.state.flow.conn() as c:
        with first, second:
            audit.record(c, "demo", "a step", "project", "demo")
            audit.record(c, "demo", "own step", "project", "demo", actor_type="moshpit", actor_id="moshpit")
        c.commit()
    step, own = rows(f, before)
    assert (step["actor_type"], step["actor_id"]) == ("mcp", "bot")
    assert '"po_agent"' in step["detail"]
    assert own["actor_type"] == "moshpit"


@pytest.mark.parametrize("who,left", [("outside agent", 1), ("person", 0)])
def test_only_a_person_sets_the_leads_retry_count_to_zero(mc, who, left):  # noqa: F811
    f = mc[0]
    with f.c.app.state.flow.conn() as c:
        audit.record(c, "demo", "review retried", "task", "T-1", actor_type="agent", actor_id="A-01")
        if who == "person":
            audit.record(c, "demo", "changed task status", "task", "T-1")
        else:
            with audit.outside("bot"):
                audit.record(c, "demo", "changed task status", "task", "T-1")
        assert retry.lead_retries(c, "demo", "T-1") == left


def test_work_that_outlives_the_call_drops_the_mark(mc):  # noqa: F811
    f = mc[0]
    with audit.outside("bot"):
        kept = copy_context()  # what a task started during the call carries
    before = newest(f)
    with f.c.app.state.flow.conn() as c:
        kept.run(audit.record, c, "demo", "a later step", "project", "demo")
        c.commit()
    assert [r["actor_type"] for r in rows(f, before)] == ["human"]


def test_a_step_that_goes_on_after_the_call_is_still_the_callers(mc, tmp_path):  # noqa: F811
    """With a link to fetch first, the first message is sent after the call has answered."""
    f = mc[0]
    f.c.app.state.flow.fetch_wait_s = 0.1  # the fake fetcher never ends its turn
    before = newest(f)
    out = Mcp(f).ok("create_project", **create_project(f, tmp_path) | {
        "sources": [{"kind": "link", "ref": "https://example.com/a"}]})
    assert out["id"] == "second"
    sent = f.until(lambda: [r for r in rows(f, before) if r["action"] == "sent discovery message"], "the message")
    assert [(r["actor_type"], r["actor_id"]) for r in sent] == [("mcp", "orchestrator")]
