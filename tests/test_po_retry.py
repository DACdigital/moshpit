"""Try again: the way back for scenarios that are no longer being written."""

import threading

import pytest

from tests.test_acceptance import acc, po_run_ids, scenario_gates  # noqa: F401  (acc is a fixture)
from tests.test_idle_runs import actions, ended, pass_over, refuse_po_starts, runs_of
from tests.waiting import hold_open


UI = {"Sec-Fetch-Site": "same-origin"}


def retry(f, headers=UI):
    return f.c.post(f"{f.p}/acceptance/items/R-1/retry", headers={"Host": "127.0.0.1", **headers})


def given_up(f):
    """The po-agent's start is refused until the restarts are used up."""
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(4):
        pass_over(f)


def accept_po_starts(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[]' WHERE project_id = 'demo' AND id = 'po-agent'")
        c.commit()


def test_after_the_config_is_fixed_try_again_starts_the_po_agent(acc):
    f = acc
    given_up(f)
    assert "Press Try again" in f.get("/acceptance/items/R-1").json()["warning"]
    accept_po_starts(f)
    f.ok(retry(f), 202)
    f.until(lambda: scenario_gates(f), "the gate opens")


def test_try_again_reports_a_start_that_is_still_refused(acc):
    f = acc
    given_up(f)
    r = retry(f)
    assert r.status_code == 409 and r.json()["error"]["code"] == "UNKNOWN_MCP_SERVER"


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}],
                         ids=["a program", "another page", "cross site"])
def test_only_the_moshpit_ui_may_try_again(acc, headers):
    f = acc
    given_up(f)
    accept_po_starts(f)
    assert retry(f, headers).status_code == 403
    assert runs_of(f, "po-agent") == []


def test_try_again_lifts_a_persons_own_stop(acc):
    f, release, runs = acc, threading.Event(), []

    async def po(client, text, tools):
        runs.append(text)
        if len(runs) == 1:
            await hold_open(release)
        else:
            await tools.scenarios_write("R-1", f.scenarios, None)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    rid = f.until(lambda: po_run_ids(f), "po-agent running")[0]
    f.ok(f.post(f"/runs/{rid}/stop"), 202)
    f.until(ended(f, "po-agent", 1), "stopped")
    pass_over(f)
    f.ok(retry(f), 202)
    f.until(lambda: scenario_gates(f), "the gate opens")
    release.set()


def test_try_again_is_refused_while_nothing_waits_or_a_po_agent_runs(acc):
    f, release = acc, threading.Event()

    async def po(client, text, tools):
        await hold_open(release)
    f.script.on["po-agent"] = po
    assert retry(f).json()["error"]["code"] == "NOT_WAITING"
    f.plan_and_approve_specs()
    f.until(lambda: po_run_ids(f), "po-agent running")
    assert retry(f).json()["error"]["code"] == "AGENT_BUSY"
    release.set()


def test_the_restart_limit_is_shown_once_with_the_way_back(acc):
    f = acc

    async def po(client, text, tools):
        return None
    f.c.app.state.runs.idle_nudge = True
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    for n in (1, 2, 3, 4):
        f.until(ended(f, "po-agent", n), f"po-agent run {n} ended")
        pass_over(f)
    pass_over(f)
    warning = f.get("/acceptance/items/R-1").json()["warning"]
    assert "restarted 3 times" in warning and "Press Try again" in warning
    assert len(actions(f, "po-agent gave up")) == 1
