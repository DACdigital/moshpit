"""A replan for a person's answer: what counts as a source, one replan for each answer, and what waits meanwhile."""

import asyncio
import threading

import pytest

from moshpit.flow import po
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_advisor import PLAN2, build, plan  # noqa: F401  (build is a fixture)
from tests.test_late_answers import answered, lead_up, replace_as_an_older_moshpit_did, settled
from tests.fakes import FakeClient
from tests.waiting import hold_open

NOTE = "Change R-2: the list shows the format of the answer."
ASKED_ROW = "asked for a replan"


def question(f, recommendation="text"):
    out = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.1", None, "lead", "Which output format?", "", ["text", "JSON"],
                                    recommendation, False, "legal")
    return out["approval"]["id"]


def answer(f, text="JSON", recommendation="text", **kw):
    """The id of a question that the person answered."""
    aid = question(f, recommendation)
    f.ok(f.decide(aid, "answer", answer=text, **kw))
    return aid


def override(f, text, note=""):
    did = f.get("/decisions").json()["items"][0]["id"]
    return f.ok(f.post(f"/decisions/{did}/override", {"answer": text, "note": note}), 201)["id"]


def replan(f, aid, note=NOTE):
    return f.c.portal.call(f.c.app.state.flow.replan, "demo", "A-01", aid, note)


def refused(f, aid, code):
    with pytest.raises(GateError) as e:
        replan(f, aid)
    assert e.value.code == code
    return e.value.message


def asked_rows(f):
    return f.sql("SELECT object_id FROM audit_event WHERE action = ?", ASKED_ROW)


def replans(f):
    return [t for role, t in f.script.calls if role == "planner" and NOTE in t]


def holding_planner(f, doc=PLAN2):
    """A planner that writes `doc` once the returned event is set."""
    release = threading.Event()

    async def planner(client, text, tools):
        await hold_open(release)
        await tools.plan_write(doc)
        await tools.done("planned", [])
    f.script.on["planner"] = planner
    return release


def changed(spec="Context: an invented booking toy.\n\n1. Bookings are listed as JSON."):
    items = PLAN2["milestones"][0]["items"]
    return {"milestones": [{**PLAN2["milestones"][0], "items": [items[0], {**items[1], "spec": spec}]}]}


def planner_over(f):
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "planner"), "planner ended")


def dispatch(f):
    """(ids started, reasons by task title) of one pass."""
    out = f.c.portal.call(f.c.app.state.flow.dispatcher.run_pass, "demo")
    titles = {t["id"]: t["title"] for t in f.get("/tasks").json()["items"]}
    return [titles[s["task_id"]] for s in out["started"]], {titles[w["task_id"]]: w["reason"] for w in out["waiting"]}


def busy_builders(f):
    release = threading.Event()

    async def builds(client, text, tools):
        await hold_open(release)
    f.script.on.update({"backend-dev": builds, "frontend-dev": builds})
    return release


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_a_changed_spec_waits_for_its_gate_and_its_task_does_not_start_before(build, autonomy):
    f = build
    plan(f)
    if autonomy == "autonomous":
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    aid, release, building = answer(f), holding_planner(f, changed()), busy_builders(f)

    assert "for its next turn or start" in replan(f, aid)
    f.until(lambda: replans(f), "the planner has it")
    started, waits = dispatch(f)
    assert "List bookings" not in started and aid in waits["List bookings"]
    release.set()
    planner_over(f)
    gate = f.until(lambda: f.approvals("spec"), "the changed spec's gate")[0]
    assert gate["payload"]["changed"] and gate["payload"]["item_id"] == "R-2"
    assert gate["mode"] == ("lead" if autonomy == "autonomous" else "human")
    assert "List bookings" not in dispatch(f)[0]
    f.ok(f.decide(gate["id"]))
    f.until(lambda: "List bookings" in dispatch(f)[0] or f.sql(
        "SELECT 1 FROM task WHERE title = 'List bookings' AND status = 'building'"), "the task starts")
    building.set()


def test_the_planner_gets_question_answer_and_both_notes(build):
    f = build
    plan(f)
    holding_planner(f).set()
    replan(f, answer(f, note="only for the export"))
    f.until(lambda: replans(f), "the planner has it")
    assert all(part in replans(f)[0] for part in ("Which output format?", "JSON", "only for the export", NOTE))


def test_only_the_named_items_wait_and_only_until_the_planner_is_done(build):
    f = build
    plan(f)
    release, building = holding_planner(f), busy_builders(f)
    replan(f, answer(f))
    f.until(lambda: replans(f), "the planner has it")
    assert dispatch(f)[0] == ["Cancel a booking"]
    release.set()  # the same plan again: the spec stays, so nothing has to be approved
    planner_over(f)
    assert dispatch(f)[0] == ["List bookings"]
    building.set()


def test_an_item_waits_while_the_note_waits_for_a_planner(build):
    f = build
    plan(f)
    release, building = holding_planner(f), busy_builders(f)
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: f.c.app.state.flow.live_run("demo", "planner"), "a planner at work")
    aid = answer(f)
    replan(f, aid)
    settled(f)
    assert replans(f) == [] and aid in dispatch(f)[1]["List bookings"]
    release.set()
    building.set()


def test_one_planner_run_takes_several_answers(build):
    f = build
    plan(f)
    release = holding_planner(f)
    runs = len(f.sql("SELECT id FROM run WHERE agent_id IN (SELECT id FROM agent WHERE role_id = 'planner')"))
    first = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.1", None, "lead", "Which size?", "", [], "small", False,
                                      "legal")["approval"]["id"]
    f.ok(f.decide(first, "answer", answer="large"))
    replan(f, first)
    f.until(lambda: replans(f), "the planner has the first")
    replan(f, answer(f))
    settled(f)
    release.set()
    f.until(lambda: any("Which output format?" in t for t in replans(f)[1:]), "the second")
    planner_over(f)
    now = f.sql("SELECT id FROM run WHERE agent_id IN (SELECT id FROM agent WHERE role_id = 'planner')")
    assert len(now) <= runs + 2 and len(replans(f)) == 2  # never two at once, and each answer went out once


def test_the_same_answer_gives_one_replan_and_a_newer_one_gives_another(build):
    f = build
    plan(f)
    holding_planner(f).set()
    aid = answer(f)
    replan(f, aid)
    f.until(lambda: replans(f), "the first replan")
    planner_over(f)
    assert "newer answer" in refused(f, aid, "ANSWER_REPLANNED")
    assert len(asked_rows(f)) == 1

    override(f, "XML")
    replan(f, aid)
    f.until(lambda: len(replans(f)) == 2, "the second replan")
    assert "Answer: XML" in replans(f)[1] and "Answer: JSON" not in replans(f)[1]
    refused(f, aid, "ANSWER_REPLANNED")


@pytest.mark.parametrize("decider", ["lead", "mcp", "auto", "reviewer"])
def test_an_answer_that_no_person_gave_is_refused(build, decider):
    f = build
    plan(f)
    aid = answer(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET decider_kind = ? WHERE id = ?", (decider, aid))
        c.commit()
    refused(f, aid, "NOT_A_SOURCE")
    assert asked_rows(f) == []


def leads_answer(f, text="JSON"):
    aid = answer(f, text)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET decider_kind = 'lead' WHERE id = ?", (aid,))
        c.commit()
    return aid


@pytest.mark.parametrize("text", ["XML", "text"])  # "text" is the suggestion, but the crew went on with the lead's JSON
def test_the_leads_answer_counts_once_a_person_has_changed_it(build, text):
    f = build
    plan(f)
    holding_planner(f).set()
    aid = leads_answer(f)
    override(f, text)
    replan(f, aid)
    f.until(lambda: replans(f) and f"Answer: {text}" in replans(f)[0], "the planner has it")


def test_a_person_who_repeats_the_leads_answer_changes_nothing(build):
    f = build
    plan(f)
    aid = leads_answer(f)
    override(f, "json")
    refused(f, aid, "NOTHING_CHANGED")


def test_an_entry_replaced_in_the_file_only_changes_nothing(build):
    """The decisions file is the project's: only a recorded replacement replaces what the person said."""
    f = build
    plan(f)
    release = holding_planner(f)
    aid = answer(f)
    old = f.get("/decisions").json()["items"][0]
    with f.c.app.state.flow.conn() as c:
        p = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        po.add(c, p, old["question"], "XML", by="human", approval_id=aid, replaces=old["id"])
        c.commit()
    replan(f, aid)
    text = planner_text(f)
    release.set()
    assert "Answer: JSON" in text and "XML" not in text


@pytest.mark.parametrize("text", ["text", "  TEXT "])
def test_a_suggestion_that_the_person_only_confirmed_is_refused(build, text):
    f = build
    plan(f)
    refused(f, answer(f, text), "NOTHING_CHANGED")
    assert asked_rows(f) == []


def test_a_draft_that_differs_from_what_the_crew_went_on_with_counts(build):
    f = build
    plan(f)
    aid = question(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET draft_answer = '{\"text\": \"JSON\", \"by\": \"po-agent\"}' WHERE id = ?", (aid,))
        c.commit()
    f.ok(f.decide(aid, "answer", answer="JSON"))
    replan(f, aid)
    assert len(asked_rows(f)) == 1


def test_a_confirmed_suggestion_with_a_note_counts(build):
    f = build
    plan(f)
    replan(f, answer(f, "text", note="but with a header"))
    assert len(asked_rows(f)) == 1


def test_an_answer_to_a_question_without_a_recommendation_counts(build):
    f = build
    plan(f)
    replan(f, answer(f, "JSON", recommendation=""))
    assert len(asked_rows(f)) == 1


@pytest.mark.parametrize("gate", ["spec", "phase"])
def test_another_gate_that_the_person_approved_is_no_source(build, gate):
    f = build
    plan(f)
    aid = f.sql("SELECT id FROM approval WHERE gate = ? AND status = 'approved'", gate)[0]["id"]
    refused(f, aid, "PROPOSAL_NOT_APPROVED")


@pytest.mark.parametrize("end", ["open", "rejected"])
def test_a_question_without_an_answer_is_no_source(build, end):
    f = build
    plan(f)
    aid = question(f)
    if end == "rejected":
        f.ok(f.decide(aid, "reject", note="not now"))
    refused(f, aid, "NOT_A_SOURCE")


def test_before_build_there_is_no_plan_to_change(build):
    f = build
    plan(f)
    aid = answer(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
        c.commit()
    refused(f, aid, "WRONG_PHASE")
    assert asked_rows(f) == []


def test_two_calls_at_once_give_one_replan(build):
    f = build
    plan(f)
    holding_planner(f).set()
    aid, flow = answer(f), f.c.app.state.flow

    async def both():
        return await asyncio.gather(*(flow.replan("demo", "A-01", aid, NOTE) for _ in range(2)), return_exceptions=True)
    out = f.c.portal.call(both)
    assert [getattr(x, "code", "ok") for x in out] == ["ok", "ANSWER_REPLANNED"] and len(asked_rows(f)) == 1


def test_an_answer_to_a_list_question_is_a_source_and_the_notice_names_the_tools(build):
    f = build
    lead_up(f)
    q = answered(f, answer="Port 8080")
    f.until(lambda: any(r == "lead" and "differs from the suggestion" in t for r, t in f.script.calls), "told")
    text = next(t for r, t in f.script.calls if r == "lead" and "differs from the suggestion" in t)
    assert all(t in text for t in (f"moshpit_replan({q['id']}, note)", f"moshpit_brief_amend({q['id']}, section, text)",
                                   "moshpit_ask_po", "design"))
    replan(f, q["id"], "Change R-1.")
    assert len(asked_rows(f)) == 1


def test_the_notice_of_an_answer_replaced_meanwhile_names_no_tool_that_refuses_it(build):
    f = build
    answered(f, answer="Port 8080")
    override(f, "Port 9090")
    lead_up(f)
    f.until(lambda: any(r == "lead" and "Port 9090" in t for r, t in f.script.calls), "told")
    text = next(t for r, t in f.script.calls if r == "lead" and "differs from the suggestion" in t)
    assert "moshpit_replan(" in text and "moshpit_brief_amend" not in text and "moshpit_ask_po" in text


# ---- a planner that got the answer and wrote no plan ----


def failing_planner(f, how="done"):
    async def planner(client, text, tools):
        if how == "crash":
            raise RuntimeError("the worker is gone")
        await tools.done("nothing written", [])
    f.script.on["planner"] = planner


def given(f, n):
    """The n-th planner that got the answer is over."""
    f.until(lambda: len(f.sql("SELECT 1 FROM audit_event WHERE action = 'gave planner the notes'")) == n
            and not f.c.app.state.runs.role_busy("demo", "planner", or_idle=True), "the planner is over")
    settled(f)


def card(f):
    return f.get("/next").json()["action"]


@pytest.mark.parametrize("how", ["done", "crash"])
def test_a_planner_that_wrote_no_plan_allows_one_more_replan_and_the_items_wait(build, how):
    f = build
    plan(f)
    failing_planner(f, how)
    building = busy_builders(f)
    aid = answer(f)
    replan(f, aid)
    given(f, 1)
    started, waits = dispatch(f)
    assert "List bookings" not in started and "without a plan" in waits["List bookings"] and aid in waits["List bookings"]
    replan(f, aid)
    given(f, 2)
    assert "a person" in refused(f, aid, "ANSWER_REPLANNED")
    assert len(asked_rows(f)) == 2 and "List bookings" not in dispatch(f)[0]
    building.set()


def test_the_second_replan_that_writes_a_plan_frees_the_items(build):
    f = build
    plan(f)
    failing_planner(f)
    building, aid = busy_builders(f), answer(f)
    replan(f, aid)
    given(f, 1)
    holding_planner(f).set()
    replan(f, aid)
    given(f, 2)
    refused(f, aid, "ANSWER_REPLANNED")
    assert "List bookings" in dispatch(f)[0]
    building.set()


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_a_person_sees_the_answer_the_plan_does_not_follow_and_can_start_the_planner(build, autonomy):
    f = build
    plan(f)
    if autonomy == "autonomous":
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    failing_planner(f)
    aid = answer(f)
    before = card(f)
    for n in (1, 2):
        replan(f, aid)
        given(f, n)
    now = card(f)
    assert before["kind"] != "stuck" and now["kind"] == "stuck" and now["replan"] and aid in now["detail"]

    holding_planner(f).set()
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(replans(f)) == 3, "the person's planner knows the answer that is still open")
    planner_over(f)
    f.until(lambda: not card(f).get("replan"), "the card is gone")


# ---- the card while the second planner works, and after a newer answer ----


def two_failed(f):
    """The id of an answer whose replan ran once and wrote no plan."""
    plan(f)
    failing_planner(f)
    aid = answer(f)
    replan(f, aid)
    given(f, 1)
    return aid


def test_while_the_second_planner_works_the_card_says_so(build):
    f = build
    aid = two_failed(f)
    release = holding_planner(f)
    replan(f, aid)
    f.until(lambda: card(f)["title"] == "A planner is changing the plan after your answer", "the card says it")
    now = card(f)
    assert now["kind"] == "wait" and aid in now["detail"] and not now.get("replan")
    release.set()
    given(f, 2)
    f.until(lambda: "your answer" not in card(f)["title"], "the card is gone")


def test_a_newer_answer_ends_the_card_and_frees_the_items(build):
    f = build
    building = busy_builders(f)
    two_failed(f)
    assert card(f).get("replan") and "List bookings" not in dispatch(f)[0]
    override(f, "text, with a header line")
    settled(f)
    assert not card(f).get("replan")
    assert "List bookings" in dispatch(f)[0]
    building.set()


# ---- the planner gets what the person said, whatever the file says ----


def planner_text(f):
    """The part of the planner's prompt that carries the answer."""
    f.until(lambda: replans(f), "the planner has the note")
    text = replans(f)[0]
    return text[text.index("A person's answer to"):].split("Write the plan again")[0]


def edit_answer(f, old, new):
    path = f.repo / ".moshpit" / "decisions.md"
    text = path.read_text()
    assert f"- Answer: {old}" in text
    path.write_text(text.replace(f"- Answer: {old}", f"- Answer: {new}"))


@pytest.mark.parametrize("replaced", [False, True], ids=["first answer", "replaced"])
def test_an_edited_file_does_not_reach_the_planner_as_the_persons_answer(build, replaced):
    f = build
    plan(f)
    release = holding_planner(f)
    aid = answer(f)
    if replaced:
        override(f, "YAML")
    said = "YAML" if replaced else "JSON"
    edit_answer(f, said, "drop the login")
    replan(f, aid)
    text = planner_text(f)
    release.set()
    assert f"Answer: {said}" in text and "drop the login" not in text


def test_an_edited_file_does_not_turn_a_confirmed_suggestion_into_a_source(build):
    f = build
    plan(f)
    aid = answer(f, "text")
    edit_answer(f, "text", "drop the login")
    refused(f, aid, "NOTHING_CHANGED")


def test_a_replacement_recorded_without_its_text_reaches_the_planner_as_the_files(build):
    f = build
    plan(f)
    release = holding_planner(f)
    aid = answer(f)
    replace_as_an_older_moshpit_did(f, "YAML")
    replan(f, aid)
    text = planner_text(f)
    release.set()
    assert "Answer: YAML (as .moshpit/decisions.md has it)" in text


# ---- an equal answer changes nothing ----


def test_the_same_answer_typed_again_keeps_the_card_and_the_hold(build):
    f = build
    building = busy_builders(f)
    aid = two_failed(f)
    override(f, " json ")
    settled(f)
    assert card(f).get("replan") and "List bookings" not in dispatch(f)[0]
    holding_planner(f).set()
    replan(f, aid)  # the second try the lead still has
    given(f, 2)
    assert "List bookings" in dispatch(f)[0]
    building.set()


def test_the_same_answer_typed_again_before_the_replan_is_still_a_source(build):
    f = build
    plan(f)
    holding_planner(f).set()
    aid = answer(f)
    override(f, "json")
    replan(f, aid)
    assert len(asked_rows(f)) == 1


# ---- a task held for the replan does not start by hand either ----


def test_send_and_assign_refuse_a_task_held_for_a_replan_and_the_card_does_not_count_it(build):
    f = build
    plan(f)
    release, building = holding_planner(f), busy_builders(f)
    aid = answer(f)
    replan(f, aid)
    planner_text(f)
    titles = {t["id"]: t["title"] for t in f.get("/tasks").json()["items"]}
    held = next(i for i, title in titles.items() if title == "List bookings")
    out = f.ok(f.post("/build/dispatch"))
    assert "List bookings" not in [titles[x["task_id"]] for x in out["started"]]
    role = next(t["role_id"] for t in f.get("/tasks").json()["items"] if t["id"] == held)
    agent = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = ?", role)[0]["id"]
    for refusal in (f.post(f"/tasks/{held}/assign", {}), f.post("/runs", {"agent_id": agent, "task_id": held})):
        assert refusal.status_code == 409 and refusal.json()["error"]["code"] == "TASK_HELD"
        assert aid in refusal.json()["error"]["message"]
    assert "ready task" not in card(f)["title"]
    waits = {w["task_id"]: w["reason"] for w in f.get("/build/dispatcher").json()["waiting"]}
    assert aid in waits[held]  # the person reads why it waits
    release.set()
    building.set()


# ---- every question of a form ----


def test_a_form_of_two_questions_gives_the_planner_both(build):
    f = build
    plan(f)
    release = holding_planner(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        raised = approvals.raise_gate(c, flow.bus, "demo", "stuck", "form", agent_id="A-01", run_id="A-01.1", payload={
            "questions": [{"question": "Which size?"}, {"question": "Which colour?"}]})
        c.commit()
    aid = raised.approval["id"]
    f.ok(f.decide(aid, "answer", answer={"Which size?": "large", "Which colour?": "red"}))
    replan(f, aid)
    text = planner_text(f)
    release.set()
    answers = text.split("The lead's note")[0]
    assert all(part in answers for part in ("Which size?", "Answer: large", "Which colour?", "Answer: red"))


def test_the_same_answer_with_a_note_is_a_new_one(build):
    f = build
    plan(f)
    holding_planner(f).set()
    aid = answer(f)
    replan(f, aid)
    f.until(lambda: replans(f), "the first replan")
    planner_over(f)
    override(f, "JSON", note="for the export too")
    replan(f, aid)
    f.until(lambda: len(replans(f)) == 2, "the second replan")
    assert "for the export too" in replans(f)[1]


def test_an_item_still_waits_for_a_running_planner_when_a_newer_answer_comes(build):
    f = build
    plan(f)
    release, building = holding_planner(f), busy_builders(f)
    replan(f, answer(f))
    f.until(lambda: replans(f), "the planner has it")
    override(f, "XML")
    assert "List bookings" not in dispatch(f)[0]
    release.set()
    building.set()


def test_an_item_stays_with_a_note_that_is_kept_again_after_its_planner_did_not_start(build, monkeypatch):
    f = build
    plan(f)
    aid = answer(f)

    async def no_worker(self):
        raise RuntimeError("no worker")
    monkeypatch.setattr(FakeClient, "connect", no_worker)
    replan(f, aid)
    given(f, 3)  # each failed start gives the note back
    assert card(f)["title"] == "The planner has not taken your note"
    refused(f, aid, "ANSWER_REPLANNED")
