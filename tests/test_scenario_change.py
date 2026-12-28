"""Ordering the change of a scenario of an earlier item: who decides. Nothing on main changes here; the test task and
the merge come later."""

import json

import pytest

from moshpit.flow import discovery, scenario_change
from moshpit.gates import approvals
from moshpit.integrations import config
from moshpit.workers.mcp import build_tools
from tests.scenario_change_env import FORGE, NEW, QUOTE, UI, WHY, approval, approve, code_of, order, question, set_autonomy
from tests.test_approvals import set_rules
from tests.test_signed_brief import sign
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_flow import flow  # noqa: F401 - the fixture


def test_a_person_who_orders_a_change_has_decided_it(f):
    out = order(f, by="person", quote="")
    assert out["status"] == "approved" and out["decider"] == "person" and out["approval_id"] is None


def test_the_lead_of_an_autonomous_project_decides_with_a_persons_answer_as_source(f):
    aid = question(f)
    set_autonomy(f, "autonomous")
    out = order(f, source=aid)
    assert out["status"] == "approved" and out["decider"] == "lead" and out["quote"] == QUOTE


def test_an_answered_agent_question_counts_too(f):
    aid = question(f, gate="stuck")
    set_autonomy(f, "autonomous")
    assert order(f, source=aid)["status"] == "approved"


def test_in_a_supervised_project_a_person_decides_although_the_source_is_good(f):
    out = order(f, source=question(f))
    assert out["status"] == "proposed"
    gate = approval(f, out["approval_id"])
    assert gate["gate"] == "scenario_change" and gate["mode"] == "human" and gate["status"] == "open"
    assert gate["payload"]["source_problem"] is None
    [change] = gate["payload"]["changes"]
    assert change["id"] == "S1" and change["old"]["title"] == "Negative numbers"
    assert change["new"] == {k: NEW[k] for k in ("given", "when", "then")}


def test_removing_the_last_scenario_of_an_item_needs_a_person(f):
    aid = question(f)
    set_autonomy(f, "autonomous")
    out = order(f, source=aid, scenarios=[{"id": "S1", "removed": True}])
    assert out["status"] == "proposed"
    assert approval(f, out["approval_id"])["mode"] == "human"


def test_no_gate_rule_and_no_lead_decides_it(f):
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("scenario_change", "auto", None, None), autonomy="autonomous")
        c.commit()
    out = order(f)
    gate = approval(f, out["approval_id"])
    assert gate["status"] == "open" and gate["mode"] == "human"


def test_the_persons_yes_and_no(f):
    out = order(f)
    f.ok(f.decide(out["approval_id"], "reject", reason="no"))
    status = lambda: [r["status"] for r in f.sql("SELECT status FROM scenario_change ORDER BY rowid")]  # noqa: E731
    assert status() == ["rejected"]
    out = order(f)  # a rejected one does not block the next
    assert f.decide(out["approval_id"]).status_code == 403  # a yes comes from moshpit's own page only
    f.ok(approve(f, out["approval_id"]))
    assert status() == ["rejected", "approved"]
    assert f.sql("SELECT scenarios FROM scenario_set WHERE item_id = 'R-0'")[0]["scenarios"].count("product") == 0


def test_it_is_off_until_the_rest_is_built(f):
    f.c.app.state.flow.scenario_changes = False
    assert code_of(lambda: order(f)) == "NOT_AVAILABLE"


def test_a_project_that_merges_on_github_is_refused(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET merges_on_github = 1 WHERE id = 'T-1'")
        c.commit()
    assert code_of(lambda: order(f)) == "NOT_AVAILABLE"


def test_a_person_orders_it_from_the_page_only(f):
    body = {"item": "R-0", "scenarios": [NEW], "reason": WHY}
    for headers in ({"Host": "127.0.0.1"}, UI | {"Sec-Fetch-Site": "cross-site"}):
        assert f.c.post(f"{f.p}/tasks/T-1/scenario-change", json=body, headers=headers).status_code == 403
    assert not f.sql("SELECT 1 FROM scenario_change")
    r = f.c.post(f"{f.p}/tasks/T-1/scenario-change", json=body, headers=UI)
    assert r.status_code == 201 and r.json()["status"] == "approved", r.text


def test_approving_the_discovery_gate_records_the_brief_as_it_was(flow):  # noqa: F811
    aid = sign(flow)
    [row] = flow.sql("SELECT detail FROM audit_event WHERE action = ?", scenario_change.SIGNED)
    detail = json.loads(row["detail"])
    assert detail["kind"] == "human" and detail["brief"]["scope"] == "scope text"
    assert aid


@pytest.mark.parametrize("on", [False, True])
def test_the_lead_is_offered_the_tool_only_when_it_can_work(on):
    class Tools:
        lead_findings = False
        scenario_changes = on

    assert ("moshpit_scenario_change" in {t.name for t in build_tools(Tools(), True, "lead")}) is on


def test_a_lead_run_orders_it_through_its_tool(f):
    said = []

    async def lead(client, text, tools):
        if "Task T-1 is stuck" in text:
            said.append(await tools.scenario_change("T-1", "R-0", [NEW], WHY, "", ""))

    f.script.on["lead"] = lead
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "ACCEPTANCE_RED_ON_MAIN", "R-0 S1 is red")
    f.until(lambda: said, "the lead used the tool")
    assert said[0].startswith("ok. SC-1 waits for a person (AP-") and said[0].endswith("no source is given.")


@pytest.mark.parametrize("status", ["review", "waived", "not built"])
def test_only_an_item_whose_tests_the_merge_check_runs_can_be_changed(f, status):
    with f.c.app.state.flow.conn() as c:
        if status == "not built":
            c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-90'")
        else:
            c.execute("UPDATE scenario_set SET status = ? WHERE item_id = 'R-0'", (status,))
        c.commit()
    assert code_of(lambda: order(f)) == "NOT_AN_EARLIER_ITEM"


@pytest.mark.parametrize("case", ["has a pull request", "gets one", "nobody can read the settings"])
def test_a_task_that_goes_over_github_is_refused(f, case):
    with f.c.app.state.flow.conn() as c:
        if case == "has a pull request":
            c.execute("UPDATE task SET pr_number = 7 WHERE id = 'T-1'")
        else:
            (config.data_dir_of(c) / "integrations.yaml").write_text(FORGE if case == "gets one" else "demo: 5\n")
            c.execute("UPDATE project SET autonomy = 'autonomous'")
        c.commit()
    assert code_of(lambda: order(f)) == "NOT_AVAILABLE"


@pytest.mark.parametrize("end", ["cancelled", "done"])
def test_a_yes_for_a_task_that_is_over_withdraws_the_change(f, end):
    out = order(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE id = 'T-1'", (end,))
        c.commit()
    r = f.ok(approve(f, out["approval_id"]))
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "withdrawn"
    assert r["effects"] == {"scenario_change": "withdrawn", "why": f"T-1 is {end}"}


def test_the_lead_is_told_when_its_order_is_decided_at_once(f):
    said = []
    aid = question(f)
    set_autonomy(f, "autonomous")

    async def lead(client, text, tools):
        if "Task T-1 is stuck" in text:
            said.append(await tools.scenario_change("T-1", "R-0", [NEW], WHY, aid, QUOTE))

    f.script.on["lead"] = lead
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "ACCEPTANCE_RED_ON_MAIN", "R-0 S1 is red")
    f.until(lambda: said, "the lead used the tool")
    assert said == ["ok. SC-1 is decided: the tests of R-0 change with T-1."]



def test_a_brief_that_cannot_be_read_does_not_stop_the_steps_after_signing(flow, tmp_path):  # noqa: F811
    for sections in discovery.DOCS.values():
        for key, (_, required) in sections.items():
            if required:
                flow.ok(flow.c.put(flow.p + f"/discovery/sections/{key}", json={"text": "text", "complete": True}))
    aid = flow.ok(flow.post("/discovery/sign"), 201)["approval"]["id"]
    seen = flow.get("/discovery").json()["fingerprint"]
    brief = discovery.ddir(flow.repo) / "brief.md"
    service = flow.c.app.state.flow
    with service.conn() as c:  # the file breaks between the check of the read text and the steps after the yes
        a = approvals.decide(c, service.bus, "demo", aid, "approve", decider_kind="human", decider_id="po", seen=seen,
                             note="Sums only.")
        brief.rename(tmp_path / "kept.md")
        brief.symlink_to(tmp_path / "kept.md")
        effects = service.after_decision(c, a)
    assert "not kept" in effects["signed_error"]
    assert not flow.sql("SELECT 1 FROM audit_event WHERE action = ?", scenario_change.SIGNED)
    assert flow.sql("SELECT 1 FROM audit_event WHERE action = 'recorded decision' AND"
                    " json_extract(detail, '$.approval') = ?", aid)  # the signing note: the steps after it ran
