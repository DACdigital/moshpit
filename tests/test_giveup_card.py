"""The home card when work waits for the acceptance check, and the line that keeps it from saying "All quiet" while a
task is open."""

import json
import threading

import pytest

from moshpit.events import EventBus, append_run_event
from moshpit.flow import next_action
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import set_command
from tests.test_acceptance import acc, po_run_ids, scenario_gates, to_scenario_gate  # noqa: F401  (acc is a fixture)
from tests.test_idle_runs import ended, pass_over
from tests.test_po_retry import given_up, retry
from tests.waiting import hold_open


def move(f):
    return f.ok(f.get("/next"))["action"]


def po_idle(f):
    flow = f.c.app.state.flow

    def idle():
        with flow.conn() as c:
            return not flow._po_busy(c, "demo")
    f.until(idle, "the po-agent run ended")


def give_up(f):
    """The po-agent ends again and again without saving scenarios, until moshpit stops starting it."""
    async def po(client, text, tools):
        await tools.done("could not write them", [])

    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    for _ in range(4):
        po_idle(f)
        f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'po-agent gave up'")


def test_a_po_agent_given_up_on_is_on_the_card_until_a_person_tries_again(acc):  # noqa: F811
    give_up(acc)
    a = move(acc)
    assert (a["kind"], a["title"], a["retry_item"]) == ("stuck", "The PO agent gave up on T-1", "R-1")
    assert "restarted 3 times and saved no scenarios." in a["detail"] and "R-1" in a["detail"]

    async def po(client, text, tools):
        await tools.scenarios_write("R-1", acc.scenarios, None)

    acc.script.on["po-agent"] = po
    acc.ok(retry(acc), 202)
    acc.until(lambda: scenario_gates(acc), "scenarios gate")
    assert "retry_item" not in move(acc)


def test_the_card_gives_the_last_error_of_the_po_agent_without_home_paths(acc):  # noqa: F811
    give_up(acc)
    with acc.c.app.state.flow.conn() as c:
        rid = c.execute("SELECT r.id FROM run r JOIN agent a ON a.id = r.agent_id WHERE a.role_id = 'po-agent'"
                        " ORDER BY r.rowid DESC LIMIT 1").fetchone()["id"]
        for kind, payload in (
                ("tool_call", {"id": "t1", "name": "mcp__moshpit__moshpit_scenarios_write", "input": {"item_id": "R-1"}}),
                ("tool_result", {"id": "t1", "ok": False,
                                 "summary": "GateError: S1 has no 'then' in /home/someone/notes/draft.md"})):
            append_run_event(c, None, "demo", rid, kind, payload)
        c.commit()
    detail = move(acc)["detail"]
    assert "Last error: GateError: S1 has no 'then'" in detail and "/home/someone" not in detail


def test_a_po_agent_that_could_not_be_started_is_on_the_card(acc):  # noqa: F811
    given_up(acc)
    a = move(acc)
    assert (a["title"], a["retry_item"]) == ("The PO agent gave up on T-1", "R-1")
    assert "could not be started (UNKNOWN_MCP_SERVER)" in a["detail"]


def test_a_po_agent_a_person_stopped_is_waiting_not_given_up(acc):  # noqa: F811
    release, runs = threading.Event(), []

    async def po(client, text, tools):
        runs.append(text)
        await hold_open(release)

    acc.script.on["po-agent"] = po
    acc.plan_and_approve_specs()
    rid = acc.until(lambda: po_run_ids(acc), "po-agent running")[0]
    acc.ok(acc.post(f"/runs/{rid}/stop"), 202)
    acc.until(ended(acc, "po-agent", 1), "stopped")
    pass_over(acc)
    release.set()
    a = move(acc)
    assert (a["title"], a["retry_item"]) == ("The PO agent waits for you on T-1", "R-1")


def test_cancelled_acceptance_tests_are_on_the_card_until_waived(acc):  # noqa: F811
    acc.ok(acc.decide(to_scenario_gate(acc)["id"]))
    with acc.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-2'")
        c.commit()
    a = move(acc)
    assert (a["kind"], a["title"], a["waive_item"]) == ("stuck", "The acceptance tests of R-1 were cancelled", "R-1")
    assert "T-1" in a["detail"]
    acc.ok(acc.post("/acceptance/items/R-1/waive", json={"note": "checked by hand"}), 201)
    assert "waive_item" not in move(acc)


# never "All quiet" over an open task ---------------------------------------------------------------

@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.commit()
    set_command(conn, "test", "python3 -m pytest")
    return "demo"


def task(conn, status):
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at, owns)"
                 " VALUES ('demo', 'T-9', 'u9', 'build', 'Add sum', ?, 'backend-dev', 'moshpit/t-9', 'test',"
                 " strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), '[]')", (status,))
    conn.commit()


def review(conn, verdict):
    conn.execute("INSERT INTO review (project_id, uid, task_id, verdict, findings, summary, created_at)"
                 " VALUES ('demo', 'r1', 'T-9', ?, ?, '', '2026-01-01T00:00:00Z')", (verdict, json.dumps([])))
    conn.commit()


@pytest.mark.parametrize("status, verdict, lead_gate, says", [
    ("building", None, False, "no builder is running"),
    ("review", None, False, "no review is running"),
    ("review", "approve", False, "no merge was requested"),
    ("review", "approve", True, "the lead has not decided its merge"),
], ids=["building", "no-review", "no-merge", "merge-with-lead"])
def test_an_open_task_is_never_all_quiet(conn, pid, status, verdict, lead_gate, says):
    task(conn, status)
    if verdict:
        review(conn, verdict)
    if lead_gate:
        a = approvals.raise_gate(conn, EventBus(), "demo", "merge", "Merge T-9", task_id="T-9", payload={}).approval
        conn.execute("UPDATE approval SET mode = 'lead', status = 'open' WHERE project_id = 'demo' AND id = ?", (a["id"],))
        conn.commit()
    a = next_action.compute(conn, pid)["action"]
    assert a["title"].startswith("T-9 waits") and says in a["detail"]
