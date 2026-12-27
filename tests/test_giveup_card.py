"""The home card when work waits for the acceptance check, and the line that keeps it from saying "All quiet" while a
task is open."""

import json
import threading

import pytest

from moshpit import audit
from moshpit.events import EventBus, append_run_event
from moshpit.flow import acceptance, next_action
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import set_command
from tests.test_acceptance import acc, po_run_ids, scenario_gates, to_scenario_gate, waive  # noqa: F401  (acc is a fixture)
from tests.test_idle_runs import ended, pass_over
from tests.test_po_retry import given_up, retry
from tests.waiting import hold_open


def built(f):
    """T-1 is built and waits in review: its merge is what the scenarios hold."""
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-1'")
        c.commit()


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
    built(f)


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
    built(acc)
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
    built(acc)
    a = move(acc)
    assert (a["title"], a["retry_item"]) == ("The PO agent waits for you on T-1", "R-1")


def test_cancelled_acceptance_tests_are_on_the_card_until_waived(acc):  # noqa: F811
    acc.ok(acc.decide(to_scenario_gate(acc)["id"]))
    built(acc)
    with acc.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-2'")
        c.commit()
    a = move(acc)
    assert (a["kind"], a["title"], a["waive_item"]) == ("stuck", "The acceptance tests of R-1 were cancelled", "R-1")
    assert "T-1" in a["detail"]
    assert waive(acc, {"note": "checked by hand"}).status_code == 201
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


def task(conn, status, item=None, tid="T-9"):
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, item_id, title, status, role_id, branch, created_by,"
                 " created_at, owns) VALUES ('demo', ?, ?, 'build', ?, 'Add sum', ?, 'backend-dev', 'moshpit/t', 'test',"
                 " strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), '[]')", (tid, tid, item, status))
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
    ("review", None, False, "scenarios of R-1 are not approved yet"),
], ids=["building", "no-review", "no-merge", "merge-with-lead", "scenarios-being-written"])
def test_an_open_task_is_never_all_quiet(conn, pid, status, verdict, lead_gate, says):
    written = "scenarios" in says  # the po-agent is on them: no give-up, only the merge waits
    task(conn, status, "R-1" if written else None)
    if written:
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, updated_at) VALUES ('demo', 'R-1', 'writing', '')")
        conn.commit()
    if verdict:
        review(conn, verdict)
    if lead_gate:
        a = approvals.raise_gate(conn, EventBus(), "demo", "merge", "Merge T-9", task_id="T-9", payload={}).approval
        conn.execute("UPDATE approval SET mode = 'lead', status = 'open' WHERE project_id = 'demo' AND id = ?", (a["id"],))
        conn.commit()
    out = next_action.compute(conn, pid)
    a = out["action"]
    assert a["title"].startswith("T-9 waits") and says in a["detail"]
    assert not lead_gate or out["waiting_on"] == "agents"


def held(conn, item="R-1", tid="T-9"):
    """A builder task in review whose item's scenarios the po-agent was given up on."""
    task(conn, "review", item, tid)
    conn.execute("INSERT INTO scenario_set (project_id, item_id, status, updated_at) VALUES ('demo', ?, 'writing', '')", (item,))
    audit.record(conn, "demo", "po-agent gave up", "scenarios", item, {"restarts": 3}, actor_type="moshpit",
                 actor_id="moshpit")
    conn.commit()


def needed(conn):
    return acceptance.person_needed(conn, dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()))


@pytest.mark.parametrize("why_not", ["switched off", "exempt", "no open task"])
def test_no_card_where_no_merge_waits_for_the_scenarios(conn, repo, pid, why_not):
    held(conn)
    assert needed(conn)
    if why_not == "switched off":
        (repo / ".moshpit" / "project.yaml").write_text("acceptance: false\n")
    else:
        conn.execute("UPDATE scenario_set SET exempt = '[\"T-9\"]'" if why_not == "exempt" else "UPDATE task SET status = 'done'")
    assert needed(conn) is None


def test_the_last_error_is_from_a_run_of_the_same_item_and_is_short_without_addresses(conn, pid):
    held(conn)
    held(conn, "R-2", "T-10")
    conn.execute("UPDATE scenario_set SET status = 'approved' WHERE item_id = 'R-2'")  # written since, but its run is newer
    agent = conn.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'po-agent'").fetchone()["id"]
    for rid, item, said in (("run-1", "R-1", "cannot reach http://host.example/x " + "y" * 300), ("run-2", "R-2", "other")):
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                     " VALUES ('demo', ?, ?, ?, 'build', '', '')", (rid, rid, agent))
        append_run_event(conn, None, "demo", rid, "tool_call", {"input": {"item_id": item}})
        append_run_event(conn, None, "demo", rid, "error", {"message": said})
        append_run_event(conn, None, "demo", rid, "tool_result", {"ok": True, "summary": "noted"})
        append_run_event(conn, None, "demo", rid, "tool_result", {"ok": False})  # a failure that says nothing
    conn.commit()
    error = needed(conn)["detail"].split("Last error: ")[1].split(". T-9")[0]
    assert error.startswith("cannot reach <url> yyy") and len(error) == 200
    audit.record(conn, "demo", "scenarios not started", "scenarios", "R-1", {"code": "NO_MODEL", "gave_up": True},
                 actor_type="moshpit", actor_id="moshpit")
    assert "Last error" not in needed(conn)["detail"]  # no run was started: an older run's error is not the reason


@pytest.mark.parametrize("status, other_ready, title", [
    ("review", True, "The PO agent gave up on T-9"),
    ("ready", False, "Send 1 ready task to the crew"),
    ("building", False, "The PO agent gave up on T-9"),
], ids=["a merge waits", "the task is not built", "nothing else to do"])
def test_the_card_comes_first_only_while_a_merge_waits(conn, pid, status, other_ready, title):
    held(conn)
    conn.execute("UPDATE task SET status = ? WHERE id = 'T-9'", (status,))
    if other_ready:
        task(conn, "ready", tid="T-10")
    conn.commit()
    assert next_action.compute(conn, pid)["action"]["title"] == title


@pytest.mark.parametrize("first", ["ready", "building"])
def test_the_item_whose_merge_waits_is_named_before_an_earlier_one(conn, pid, first):
    held(conn)
    conn.execute("UPDATE task SET status = ? WHERE id = 'T-9'", (first,))
    held(conn, "R-2", "T-10")
    assert next_action.compute(conn, pid)["action"]["title"] == "The PO agent gave up on T-10"
