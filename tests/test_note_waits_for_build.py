"""A note for an item whose work is being built is not lost: it waits, and a planner gets it when the build ends."""

import asyncio
import threading

import pytest

from moshpit.flow import replan, stall
from tests.flow_env import noop
from tests.test_advisor import proposing
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_notes_api import UI, write
from tests.test_replan_for_answer import override
from tests.waiting import hold_open

TITLES = ("A", "B", "C")
ITEM = {"id": "R-1", "title": "Toy", "spec": "1. a works.\n2. b works.\n3. c works.",
        "tasks": [{"title": t, "owns": [f"{t}.py"], "covers": str(n), "role": "backend-dev"}
                  for n, t in enumerate(TITLES, 1)]}
NEW_SPEC = "The note is applied.\n\n" + ITEM["spec"]
NOTE = "NOTE-BLUE: say blue."


def doc(spec=ITEM["spec"]):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [{**ITEM, "spec": spec}]}]}


class Running:
    """One item with three tasks: A is being built, B's spec gate is open, C is approved and ready."""

    def __init__(self, f):
        self.f, self.prompts, self.errors, release = f, [], [], threading.Event()
        self.release = release
        self.hold, self.go = False, threading.Event()  # with hold, a planner given the note keeps its turn open

        async def planner(client, text, tools):
            self.prompts.append(text)
            if self.hold and "NOTE-BLUE" in text:
                await hold_open(self.go)
                return
            try:
                await tools.plan_write(doc(NEW_SPEC if "NOTE-BLUE" in text else ITEM["spec"]))
            except Exception as e:  # the agent sees the refusal as text
                self.errors.append(str(e))

        async def builder(client, text, tools):
            await hold_open(release)

        f.script.on.update({"planner": planner, "backend-dev": builder, "lead": noop})
        f.ok(f.post("/agents", {"role": "backend-dev", "stage_name": "Second Dev"}), 201)  # one is free for C
        f.ok(f.post("/planning/start"), 201)
        f.until(lambda: len(f.approvals("spec")) == 3, "spec gates")
        self.ids = {t["title"]: t["id"] for t in f.get("/tasks").json()["items"]}
        self.gates = {a["task_id"]: a["id"] for a in f.approvals("spec")}
        for title in ("A", "C"):
            f.ok(f.decide(self.gates[self.ids[title]]))
        f.ok(f.post(f"/tasks/{self.ids['A']}/assign"), 201)
        f.until(lambda: f.task(self.ids["A"])["status"] == "building", "A builds")
        f.until(lambda: not f.c.app.state.runs.role_busy("demo", "planner", or_idle=True), "first planner over")

    def reject_b(self):
        self.f.ok(self.f.decide(self.gates[self.ids["B"]], "reject", note=NOTE))

    def end_build(self):
        self.f.ok(self.f.post(f"/tasks/{self.ids['A']}/transition", {"to": "cancelled"}))

    def told(self):
        return [p for p in self.prompts if "NOTE-BLUE" in p]

    def settle(self):
        self.f.c.portal.call(asyncio.sleep, 0.3)

    def applied(self):
        return "The note is applied." in (self.f.repo / ".moshpit/specs/R-1.md").read_text()


@pytest.fixture
def running(build_flow):  # noqa: F811
    r = Running(build_flow)
    yield r
    r.go.set()
    r.release.set()


def test_a_rejected_spec_note_waits_for_the_build_and_is_then_applied(running):
    running.reject_b()
    running.settle()
    running.f.c.portal.call(running.f.c.app.state.flow.drain_start_queue)
    assert not running.told() and not running.errors  # no planner that could only be refused
    running.end_build()
    running.f.until(running.applied, "the note is applied")
    assert len(running.told()) == 1 and not running.errors


def test_a_waiting_note_starts_no_further_build_of_its_item(running):
    running.reject_b()
    f, c = running.f, running.ids["C"]
    d = f.ok(f.post("/build/dispatch"))
    assert c not in [s["task_id"] for s in d["started"]]
    assert "a note for its item waits" in next(w["reason"] for w in d["waiting"] if w["task_id"] == c)


@pytest.mark.parametrize("path", ["/build/dispatch", "/build/dispatcher/pass"], ids=["by hand", "dispatcher"])
def test_no_dispatch_starts_the_waiting_item(running, path):
    running.reject_b()
    f = running.f
    f.ok(f.post(path))
    assert f.task(running.ids["C"])["status"] == "ready"
    assert "ready task" not in f.c.get(f.p + "/next").text  # nothing to send to the crew
    assert "a note for its item waits" in f.post(f"/tasks/{running.ids['C']}/assign").json()["error"]["message"]


def test_the_item_builds_again_once_the_planner_has_the_note(running):
    running.reject_b()
    running.end_build()
    f, c = running.f, running.ids["C"]
    f.until(running.applied, "the note is applied")
    f.until(lambda: not f.sql("SELECT 1 FROM held_step"), "nothing waits")
    assert "a note for its item waits" not in str(f.ok(f.post("/build/dispatch")))
    assert f.task(c)["status"] != "ready" or f.approvals("spec")  # started, or the new spec waits for its approval


def test_a_note_given_with_plan_more_work_comes_again_after_the_build(running):
    f = running.f
    f.ok(f.post("/planning/start", {"note": "NOTE-BLUE: R-1 says blue."}), 201)
    f.until(lambda: running.errors, "the planner is refused")
    assert "TASK_ACTIVE" in running.errors[0] or "work running" in running.errors[0]
    running.end_build()
    f.until(running.applied, "the note is applied")
    assert len(running.told()) == 2


def test_a_ticked_feedback_note_comes_again_after_the_build(running):
    f = running.f
    nid = f.ok(write(f, "NOTE-BLUE: R-1 says blue."), 201)["id"]
    f.ok(f.c.post(f.p + "/planning/start", json={"note_ids": [nid]}, headers=UI), 201)
    f.until(lambda: running.errors, "the planner is refused")
    running.end_build()
    f.until(running.applied, "the note is applied")
    assert len(running.told()) == 2


def test_a_note_that_names_no_item_is_taken_to_mean_the_running_one_too(running):
    f = running.f
    f.ok(f.post("/planning/start", {"note": "Nothing more for now."}), 201)
    running.settle()
    running.end_build()
    given = lambda: len([p for p in running.prompts if "Nothing more for now." in p])  # noqa: E731
    f.until(lambda: given() == 2, "the note comes again")


def test_a_replan_note_about_a_running_item_reaches_the_planner_again_after_the_build(running):
    f, said = running.f, []

    async def lead(client, text, tools):
        if "The PO accepted advisor proposal" in text:
            aid = f.sql("SELECT id FROM approval WHERE gate = 'proposal'")[0]["id"]
            said.append(await tools.replan(aid, "NOTE-BLUE: R-1 says blue."))
            await tools.proposal_applied(aid, "done")
    f.script.on.update({"advisor": proposing(1), "lead": lead})
    f.ok(f.post("/advisor", {}), 201)
    proposal = f.until(lambda: f.get("/inbox").json()["proposals"], "proposal")[0]
    f.ok(f.decide(proposal["id"]))
    f.until(lambda: said and running.errors, "the replan is refused")
    assert "R-1 is being built" in said[0]
    running.end_build()
    f.until(running.applied, "the note is applied")


def refused(running):
    f = running.f
    f.c.portal.call(f.c.app.state.flow.drain_start_queue)  # as after any other run ends, during the planner's turn
    f.ok(f.post("/build/dispatch"))
    f.ok(f.post("/build/dispatcher/pass"))
    assert f.task(running.ids["C"])["status"] == "ready"


def starts_after_the_planner(running):
    f = running.f
    running.go.set()
    f.until(lambda: not f.sql("SELECT 1 FROM held_step"), "nothing waits")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.task(running.ids["C"])["status"] == "building", "C builds")


def test_the_item_stays_held_while_the_planner_has_the_note_after_the_build(running):
    running.hold = True
    running.reject_b()
    running.end_build()
    running.f.until(running.told, "the planner has the note")
    refused(running)
    starts_after_the_planner(running)


@pytest.mark.parametrize("given", ["rejected spec", "plan more work"])
def test_a_note_holds_an_item_with_nothing_being_built_until_the_planner_is_done(running, given):
    running.hold = True
    running.end_build()  # nothing of the item is being built when the note is given
    if given == "rejected spec":
        running.reject_b()
    else:
        running.f.ok(running.f.post("/planning/start", {"note": "NOTE-BLUE: R-1 says blue."}), 201)
    running.f.until(running.told, "the planner has the note")
    refused(running)
    starts_after_the_planner(running)


@pytest.mark.parametrize("again", ["NOTE-BLUE: R-1 says blue.", "NOTE-RED: R-1 says red."], ids=["same note", "other note"])
def test_a_plan_more_work_note_that_is_refused_takes_no_hold_away_or_adds_one(running, again):
    running.hold = True
    running.end_build()
    running.f.ok(running.f.post("/planning/start", {"note": "NOTE-BLUE: R-1 says blue."}), 201)
    running.f.until(running.told, "the planner has the note")
    before = running.f.sql("SELECT args FROM held_step")
    assert running.f.post("/planning/start", {"note": again}).status_code == 409  # a second click, the planner busy
    assert running.f.sql("SELECT args FROM held_step") == before


def test_a_run_started_directly_does_not_start_a_held_task(running):
    running.reject_b()
    f, c = running.f, running.ids["C"]
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'backend-dev' AND id NOT IN"
                  " (SELECT agent_id FROM task WHERE agent_id IS NOT NULL)")[0]["id"]
    r = f.post("/runs", {"agent_id": agent, "task_id": c})
    assert r.status_code == 409 and "a note for its item waits" in r.json()["error"]["message"]
    assert f.task(c)["status"] == "ready"


def test_a_delivery_while_the_planner_is_starting_does_not_drop_the_hold(running):
    running.end_build()
    f, flow = running.f, running.f.c.app.state.flow

    async def start_is_under_way():
        async with flow.noted("demo", "NOTE-BLUE: R-1 says blue."):  # the planner is not at work yet
            other = asyncio.create_task(flow.deliver_planner_notes("demo"))  # as after any run ends
            for _ in range(5):
                await asyncio.sleep(0)
            out = await flow.dispatch("demo")
        await other
        return out
    out = f.c.portal.call(start_is_under_way)
    assert running.ids["C"] not in [s["task_id"] for s in out["started"]]


def test_a_blank_plan_more_work_note_holds_nothing(running):
    running.f.ok(running.f.post("/planning/start", {"note": "  \n "}), 201)
    assert not running.f.sql("SELECT 1 FROM held_step")


def test_the_dispatcher_panel_says_a_note_holds_the_task_and_does_not_pick_it(running):
    running.reject_b()
    seen = running.f.get("/build/dispatcher").json()
    assert next(w["reason"] for w in seen["waiting"] if w["task_id"] == running.ids["C"]) == \
        "a note for its item waits for the planner"
    assert (seen["next"] or {}).get("task_id") != running.ids["C"]


def answer_replan(running, note="R-1 follows the answer."):
    """The person answers a question of the lead, and the lead asks for a replan (of R-1 by default)."""
    f = running.f
    gate = f.c.app.state.flow.ask_po("demo", "A-01", "A-01.1", None, "lead", "Which format?", "", [], "text", False,
                                     "legal")
    aid = gate["approval"]["id"]
    f.ok(f.decide(aid, "answer", answer="JSON"))
    f.c.portal.call(f.c.app.state.flow.replan, "demo", "A-01", aid, note)
    return aid


def answer_planner(running, *, writes=True):
    """A planner that applies the answer to R-1, and leaves R-1 as it was where moshpit refuses that."""
    async def planner(client, text, tools):
        running.prompts.append(text)
        if not writes:
            await tools.done("nothing", [])
            return
        try:
            await tools.plan_write(doc(NEW_SPEC if "changes the plan" in text else ITEM["spec"]))
        except Exception as e:  # the agent sees the refusal as text
            running.errors.append(str(e))
            await tools.plan_write(doc())

    running.f.script.on["planner"] = planner


def given(running):
    return [p for p in running.prompts if "changes the plan" in p]


def open_answers(f):
    with f.c.app.state.flow.conn() as c:
        return [x["state"] for x in replan.for_answers(c, "demo")]


def planner_over(f):
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "planner", or_idle=True), "planner over")
    f.until(lambda: not f.c.app.state.flow.background, "background done")


def assign_refusal(running):
    r = running.f.post(f"/tasks/{running.ids['C']}/assign")
    assert r.status_code == 409
    return r.json()["error"]["message"]


def test_an_answer_about_an_item_being_built_comes_again_after_the_build(running):
    f = running.f
    answer_planner(running)
    answer_replan(running)
    f.until(lambda: running.errors, "the planner is refused")
    planner_over(f)
    assert open_answers(f) == []  # its plan stands; only the item that is being built waits
    assert "a note for its item waits" in assign_refusal(running)
    running.end_build()
    f.until(running.applied, "the answer is applied")
    again = given(running)[1]
    assert len(given(running)) == 2 and "While R-1 was being built" in again and "Answer: JSON" in again
    assert "R-1 follows the answer." in again


def test_an_answer_given_again_after_the_build_to_a_planner_that_writes_nothing_holds_the_item(running):
    f = running.f
    answer_planner(running)
    answer_replan(running)
    f.until(lambda: running.errors, "the planner is refused")
    planner_over(f)
    answer_planner(running, writes=False)
    running.end_build()
    f.until(lambda: len(given(running)) == 2, "the answer comes again")
    planner_over(f)
    f.c.portal.call(f.c.app.state.flow.deliver_planner_notes, "demo")
    assert open_answers(f) == [replan.ENDED]
    assert "replanned" in assign_refusal(running)


def test_an_answers_plan_does_not_release_the_hold_of_a_note(running):
    f = running.f
    running.reject_b()
    answer_planner(running)
    answer_replan(running)
    f.until(lambda: running.errors, "the planner is refused")
    planner_over(f)
    assert "a note for its item waits" in assign_refusal(running)


def test_a_note_that_is_done_does_not_release_the_hold_of_an_answer(running):
    f = running.f
    answer_planner(running, writes=False)
    answer_replan(running)
    f.until(lambda: given(running), "the planner has the answer")
    planner_over(f)
    running.prompts.clear()
    running.reject_b()
    running.end_build()
    f.until(running.told, "the note is given")
    planner_over(f)
    f.c.portal.call(f.c.app.state.flow.deliver_planner_notes, "demo")
    assert "replanned" in assign_refusal(running)


def nothing_waits(f):
    return not f.sql("SELECT 1 FROM held_step")


def item_free(running):
    """C was not held by anything: it starts."""
    running.f.ok(running.f.post(f"/tasks/{running.ids['C']}/assign"), 201)


@pytest.mark.parametrize("again", [False, True], ids=["no new replan", "replanned"])
def test_an_answer_replaced_during_the_build_is_not_given_after_it(running, again):
    f = running.f
    answer_planner(running)
    aid = answer_replan(running)
    f.until(lambda: running.errors, "the planner is refused")
    planner_over(f)
    override(f, "XML")
    if again:
        f.c.portal.call(f.c.app.state.flow.replan, "demo", "A-01", aid, "R-1 follows the newer answer.")
        planner_over(f)
    running.prompts.clear()
    running.end_build()
    f.until(lambda: nothing_waits(f), "nothing waits")
    planner_over(f)
    assert not [p for p in running.prompts if "Answer: JSON" in p]
    if again:
        assert any("Answer: XML" in p for p in running.prompts)
    else:
        assert not given(running)
        item_free(running)


def test_an_answer_replaced_while_the_planner_is_busy_is_not_given_and_holds_nothing(running):
    f, go = running.f, threading.Event()
    running.end_build()

    async def busy(client, text, tools):
        running.prompts.append(text)
        if "look again" in text:
            await hold_open(go)
        await tools.plan_write(doc())
        await tools.done("done", [])

    f.script.on["planner"] = busy
    running.prompts.clear()
    f.ok(f.post("/planning/start", {"note": "R-1: look again."}), 201)
    f.until(lambda: running.prompts, "the planner is busy")
    answer_replan(running)
    override(f, "XML")
    go.set()
    f.until(lambda: nothing_waits(f), "nothing waits")
    planner_over(f)
    assert not given(running) and open_answers(f) == []
    item_free(running)


OTHER = {"id": "R-2", "title": "Other", "spec": "1. d works.",
         "tasks": [{"title": "D", "owns": ["D.py"], "covers": "1", "role": "backend-dev"}]}


@pytest.mark.parametrize("named,held", [("R-1 and R-2 follow the answer.", {"R-1"}), ("R-2 follows the answer.", set())],
                         ids=["one of the named is built", "the built one is not named"])
def test_an_answer_waits_only_for_a_named_item_that_is_built(running, named, held):
    f = running.f

    async def adds(client, text, tools):
        both = doc()
        both["milestones"][0]["items"].append(OTHER)
        await tools.plan_write(both)
        await tools.done("done", [])

    f.script.on["planner"] = adds
    f.ok(f.post("/planning/start"), 201)
    planner_over(f)

    async def nothing(client, text, tools):
        running.prompts.append(text)
        await tools.done("nothing", [])

    f.script.on["planner"] = nothing
    with f.c.app.state.flow.conn() as c:  # nothing waits before the answer
        assert stall.noted_items(c, "demo") == set()
    answer_replan(running, named)
    planner_over(f)
    with f.c.app.state.flow.conn() as c:
        assert stall.noted_items(c, "demo") == held
    assert not [t for t in running.prompts if "While R-2 was being built" in t]


def test_a_note_in_a_queued_planner_still_holds_the_item_when_the_answer_is_replaced(running, monkeypatch):
    f, go = running.f, threading.Event()
    flow, mgr = f.c.app.state.flow, f.c.app.state.runs
    running.end_build()

    async def busy(client, text, tools):
        running.prompts.append(text)
        await hold_open(go)

    f.script.on["planner"] = busy
    running.prompts.clear()
    f.ok(f.post("/planning/start", {"note": "Look again at the plan."}), 201)
    f.until(lambda: running.prompts, "a planner is busy")
    answer_replan(running)
    f.until(lambda: not flow.background, "the note is kept")
    pending = mgr.pending_runs
    monkeypatch.setattr(mgr, "pending_runs", lambda pid: pending(pid) | {"A-04.9"})  # the queued planner
    flow._move_notes("demo", flow._waiting_notes("demo"), "A-04.9")  # its prompt has the note
    override(f, "XML")
    f.c.portal.call(flow.deliver_planner_notes, "demo")
    assert open_answers(f) == [replan.AT_WORK]
    go.set()
