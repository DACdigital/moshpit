"""Ordering the change of a scenario of an earlier item: who decides, and what counts as the source of a wish. Nothing
on main changes here; the test task and the merge come later."""

import json

import pytest

from moshpit import audit
from moshpit.flow import discovery, scenario_change
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.integrations import config
from moshpit.workers.mcp import build_tools
from tests.test_acceptance_earlier import BREAKS, merge_r1, two_items  # noqa: F401 - the fixture
from tests.test_approvals import set_rules
from tests.test_flow import flow  # noqa: F401
from tests.test_signed_brief import sign

UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}
NEW = {"id": "S1", "given": "two numbers", "when": "add is called", "then": "it returns their product"}
QUOTE = "add must multiply now"
WHY = "the person wants add to multiply"


@pytest.fixture
def f(two_items):  # noqa: F811
    merge_r1(two_items, BREAKS)
    two_items.c.app.state.flow.scenario_changes = True
    return two_items


def set_autonomy(f, value):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = ?", (value,))
        c.commit()


def question(f, answer=f"Yes, {QUOTE}.", *, by="human", outcome="answer", gate="question"):
    """A question of an agent, decided. Returns its approval id."""
    flow = f.c.app.state.flow
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", gate, "What must add do?", agent_id="A-05",
                               payload={"question": "What must add do?"})["approval"]["id"]
        c.commit()
    f.ok(f.decide(aid, outcome, answer=answer, reason="said"))
    if by != "human":
        with flow.conn() as c:
            c.execute("UPDATE approval SET decider_kind = ? WHERE project_id = 'demo' AND id = ?", (by, aid))
            c.commit()
    return aid


def order(f, *, by="lead", item="R-0", scenarios=(NEW,), source=None, quote=QUOTE, tid="T-1", reason=WHY):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        return flow.order_scenario_change(c, "demo", tid, item, list(scenarios), reason, source, quote,
                                          agent_id="A-01" if by == "lead" else None)


def code_of(call):
    with pytest.raises(GateError) as e:
        call()
    return e.value.code


def approve(f, aid):
    return f.c.post(f"{f.p}/approvals/{aid}/decide", json={"outcome": "approve"}, headers=UI)


def approval(f, aid):
    return f.get(f"/approvals/{aid}").json()


# who decides -------------------------------------------------------------------------------------------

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


@pytest.mark.parametrize("make", [
    pytest.param(lambda f: None, id="no source"),
    pytest.param(lambda f: "AP-999", id="no such approval"),
    pytest.param(lambda f: question(f, by="lead"), id="answered by the lead"),
    pytest.param(lambda f: question(f, by="mcp"), id="answered over mcp"),
    pytest.param(lambda f: question(f, by="auto"), id="answered by a rule"),
    pytest.param(lambda f: question(f, outcome="reject"), id="not answered"),
    pytest.param(lambda f: question(f, "add stays as it is"), id="quote not in the answer"),
])
def test_without_a_persons_word_a_person_decides(f, make):
    source = make(f)
    set_autonomy(f, "autonomous")
    out = order(f, source=source)
    assert out["status"] == "proposed"
    gate = approval(f, out["approval_id"])
    assert gate["mode"] == "human" and gate["payload"]["source_problem"]


def test_an_empty_quote_is_no_source(f):
    aid = question(f)
    set_autonomy(f, "autonomous")
    assert order(f, source=aid, quote="  ")["status"] == "proposed"


def test_an_answer_the_person_replaced_counts_with_its_new_text_only(f):
    aid = question(f)
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ?", aid)[0]["object_id"]
    with f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.override_decision(c, "demo", did, "No: add keeps adding, but logs.")
    set_autonomy(f, "autonomous")
    assert order(f, source=aid)["status"] == "proposed"  # the old words
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'rejected'")
        c.commit()
    assert order(f, source=aid, quote="add keeps adding, but logs")["status"] == "approved"


def signed(f, text, kind="human"):
    with f.c.app.state.flow.conn() as c:
        audit.record(c, "demo", scenario_change.SIGNED, "discovery", "demo", {"brief": {"scope": text}, "kind": kind},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()


def test_the_brief_as_a_person_signed_it_is_a_source(f):
    signed(f, f"Sums. {QUOTE}.")
    set_autonomy(f, "autonomous")
    assert order(f, source="brief")["status"] == "approved"


@pytest.mark.parametrize("make", [
    pytest.param(lambda f: None, id="no record of what was signed"),
    pytest.param(lambda f: signed(f, f"Sums. {QUOTE}.", "lead"), id="signed by the lead"),
    pytest.param(lambda f: signed(f, "Sums."), id="not in the signed text"),
])
def test_a_brief_nobody_signed_so_is_no_source(f, make):
    make(f)
    with f.c.app.state.flow.conn() as c:  # amended later: the words are in the brief now
        project = f.c.app.state.flow.project(c, "demo")
    path = discovery.ddir(project["repo_path"]) / "brief.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## Scope\n{QUOTE}\n")
    set_autonomy(f, "autonomous")
    assert order(f, source="brief")["status"] == "proposed"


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


# what can be ordered -----------------------------------------------------------------------------------

@pytest.mark.parametrize("kw,code", [
    ({"tid": "T-99"}, "TASK_NOT_FOUND"),
    ({"tid": "T-2"}, "NOT_A_CODE_TASK"),
    ({"tid": "T-90"}, "TASK_CLOSED"),
    ({"item": "R-1"}, "NOT_AN_EARLIER_ITEM"),
    ({"item": "R-7"}, "NOT_AN_EARLIER_ITEM"),
    ({"scenarios": []}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"id": "S9"}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW, NEW]}, "BAD_CHANGE"),
    ({"scenarios": [{"id": "S1", "given": "a", "when": "b"}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"then": "x" * 5000}]}, "BAD_CHANGE"),
    ({"scenarios": [NEW | {"removed": True}]}, "BAD_CHANGE"),
    ({"scenarios": ["S1"]}, "BAD_CHANGE"),
    ({"reason": "  "}, "REASON_REQUIRED"),
    ({"source": "A" * 41}, "BAD_SOURCE"),
    ({"quote": "word " * 500}, "BAD_SOURCE"),
])
def test_what_cannot_be_ordered(f, kw, code):
    assert code_of(lambda: order(f, **kw)) == code
    assert not f.sql("SELECT 1 FROM scenario_change")


def test_one_open_change_for_a_task_and_item(f):
    order(f)
    assert code_of(lambda: order(f)) == "CHANGE_OPEN"


def test_it_is_off_until_the_rest_is_built(f):
    f.c.app.state.flow.scenario_changes = False
    assert code_of(lambda: order(f)) == "NOT_AVAILABLE"


def test_a_project_that_merges_on_github_is_refused(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET merges_on_github = 1 WHERE id = 'T-1'")
        c.commit()
    assert code_of(lambda: order(f)) == "NOT_AVAILABLE"


# the person's route ------------------------------------------------------------------------------------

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


def problem(f, source, pid="demo", quote=QUOTE):
    with f.c.app.state.flow.conn() as c:
        return scenario_change.check_source(c, pid, source, quote)[0]


def test_a_project_with_no_record_of_its_signature_has_no_brief_as_a_source(f):
    assert problem(f, "brief", pid="signed-before-this") == "there is no record of the brief as it was signed"


def test_an_approval_that_is_no_question_is_no_source(f):
    gate = f.sql("SELECT id FROM approval WHERE gate = 'spec' LIMIT 1")[0]["id"]
    assert problem(f, gate) == f"{gate} is not a question"


def test_a_replaced_answer_whose_new_words_were_not_kept_is_no_source(f):
    aid = question(f)
    with f.c.app.state.flow.conn() as c:  # an override made before the words were kept
        did = c.execute("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                        " json_extract(detail, '$.approval') = ?", (aid,)).fetchone()["object_id"]
        audit.record(c, "demo", "overrode decision", "decision", did, {"new": "D-99", "note": ""})
        c.commit()
    assert "not kept" in problem(f, aid)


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


def override(f, aid, *answers):
    """The person replaces the answer of `aid`, then replaces the replacement, and so on."""
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ? ORDER BY id LIMIT 1", aid)[0]["object_id"]
    for text in answers:
        with f.c.app.state.flow.conn() as c:
            did = f.c.app.state.flow.override_decision(c, "demo", did, text)["id"]


def test_only_the_last_of_several_replaced_answers_counts(f):
    aid = question(f, "no")
    override(f, aid, "Yes, add must multiply now.", "No, add stays as it is.")
    assert problem(f, aid) == f"the quoted words are not in {aid}"
    assert problem(f, aid, quote="No, add stays as it is.") is None


@pytest.mark.parametrize("answer,quote,counts", [
    ("Yes", "e", False),
    ("...", "  ", False),  # nothing quotes nothing
    ("Yes", "Yes", True),
    ("Yes, add must multiply now.", "add", False),
    ("Yes, add must multiply now.", "add must multiply", False),  # three words of five
    ("Yes, add must multiply now.", "add must multiply now", True),
    ("Yes, add must multiply now.", "Yes, add must multiply now", True),
    ("Multiply it.", "multiply it", False),  # capitals are the person's words
    ("Multiply it.", "Multiply it", True),
    ("the padd must multiply nowhere", "add must multiply now", False),  # whole words only
    ("it returns -1 for nobody", "it returns 1 for", False),
    ("Do not let it: add must multiply now is wrong", "add must", False),
])
def test_a_quote_is_the_whole_answer_or_at_least_four_of_its_words(f, answer, quote, counts):
    aid = question(f, answer)
    assert (problem(f, aid, quote=quote) is None) is counts


@pytest.mark.parametrize("source", ["question", "brief"])
def test_the_question_and_the_whole_answer_stay_with_the_order(f, source):
    whole = f"Sums no longer. {QUOTE}."
    if source == "brief":
        signed(f, whole)
        aid, question_text = "brief", "scope"
    else:
        aid, question_text = question(f, whole), "What must add do?"
    out = order(f, source=aid)  # supervised: a person is asked
    want = {"question": question_text, "said": whole}
    assert {k: approval(f, out["approval_id"])["payload"][k] for k in want} == want
    [row] = f.sql("SELECT question, said FROM scenario_change")
    assert dict(row) == want
    [entry] = f.sql("SELECT detail FROM audit_event WHERE action = 'ordered scenario change'")
    assert {k: json.loads(entry["detail"])[k] for k in want} == want


@pytest.mark.parametrize("status", ["review", "waived", "not built"])
def test_only_an_item_whose_tests_the_merge_check_runs_can_be_changed(f, status):
    with f.c.app.state.flow.conn() as c:
        if status == "not built":
            c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-90'")
        else:
            c.execute("UPDATE scenario_set SET status = ? WHERE item_id = 'R-0'", (status,))
        c.commit()
    assert code_of(lambda: order(f)) == "NOT_AN_EARLIER_ITEM"


FORGE = ("demo:\n  push: {remote: 'git@github.com:acme/repo.git', key: '~/k'}\n"
         "  forge: {kind: github, host: github.com, token: acme}\n")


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


TWO = ["What must add do?", "What must sub do?"]
ADD, SUB = "add must multiply now", "sub must divide now too"


def two_answers(f, note=None):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", "stuck", "two questions", agent_id="A-05",
                               payload={"questions": [{"question": q} for q in TWO]})["approval"]["id"]
        c.commit()
    f.ok(f.decide(aid, "answer", answer=dict(zip(TWO, (ADD, SUB), strict=True)), note=note))
    return aid


def replace_one(f, aid, n, text, note=""):
    """The person replaces the answer of the n-th question of the approval."""
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ? ORDER BY id", aid)[n]["object_id"]
    with f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.override_decision(c, "demo", did, text, note)


@pytest.mark.parametrize("n", [0, 1])
def test_a_replaced_answer_of_one_of_several_questions_stops_counting(f, n):
    aid = two_answers(f)
    new = "No, that stays as it is."
    replace_one(f, aid, n, new)
    old, untouched = (ADD, SUB)[n], (ADD, SUB)[1 - n]
    assert problem(f, aid, quote=old) == f"the quoted words are not in {aid}"
    assert problem(f, aid, quote=new) is None
    assert problem(f, aid, quote=untouched) is None


@pytest.mark.parametrize("n", [0, 1])
def test_the_kept_question_is_the_one_that_was_answered(f, n):
    out = order(f, source=two_answers(f), quote=(ADD, SUB)[n])
    payload = approval(f, out["approval_id"])["payload"]
    assert (payload["question"], payload["said"]) == (TWO[n], (ADD, SUB)[n])


def kept(f, out):
    [row] = f.sql("SELECT said FROM scenario_change")
    [entry] = f.sql("SELECT detail FROM audit_event WHERE action = 'ordered scenario change'")
    return [row["said"], approval(f, out["approval_id"])["payload"]["said"], json.loads(entry["detail"])["said"]]


def test_the_note_on_an_answer_stays_with_the_order(f):
    out = order(f, source=two_answers(f, note="Only after I say so."), quote=ADD)
    assert kept(f, out) == [f"{ADD}\n(note: Only after I say so.)"] * 3


def test_the_notes_of_a_replaced_answer_stay_with_the_order_and_are_no_source(f):
    aid = two_answers(f, note="Only after I say so.")
    replace_one(f, aid, 0, "add must add from now", "Not before the release is out.")
    assert problem(f, aid, quote="Not before the release is out") == f"the quoted words are not in {aid}"
    out = order(f, source=aid, quote="add must add from now")
    want = ("add must add from now\n(note: Not before the release is out.)\n"
            "(note on the replaced answer: Only after I say so.)")
    assert kept(f, out) == [want] * 3


@pytest.mark.parametrize("questions", [1, 2])
def test_a_replaced_answer_from_before_the_question_was_kept(f, questions):
    flow = f.c.app.state.flow
    payload = {"question": TWO[0]} if questions == 1 else {"questions": [{"question": q} for q in TWO]}
    answer = ADD if questions == 1 else dict(zip(TWO, (ADD, SUB), strict=True))
    new = "No, that stays as it is."
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", "stuck", "asked", agent_id="A-05", payload=payload)["approval"]["id"]
        c.commit()
        approvals.decide(c, flow.bus, "demo", aid, "answer", decider_kind="human", decider_id="po", answer=answer)
        # as an older moshpit wrote them: the record of the decision names no question
        audit.record(c, "demo", "recorded decision", "decision", "D-50", {"approval": aid})
        audit.record(c, "demo", "overrode decision", "decision", "D-50", {"new": "D-51", "note": "", "answer": new})
        c.commit()
    why = problem(f, aid, quote=new)
    assert why is None if questions == 1 else "which question" in why
