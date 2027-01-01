"""A planner that asks a list question and ends without a plan: later planners are told, the lead's question holds, and
a person's different answer starts a given-up step again."""

import functools
import threading

import pytest

from moshpit.flow import autopilot
from moshpit.gates import approvals, questions
from tests.flow_env import PLAN
from tests.test_autopilot_advance import auto, flow, rows  # noqa: F401
from tests.test_autopilot_planning import card, planners
from tests.test_autopilot_turns import tries
from tests.waiting import hold_open, until

AGAIN = "do not ask this again"


class Project:
    """The flow on, with a planner that asks once, unless its prompt already has the question, and writes no plan."""

    def __init__(self, f, monkeypatch, kind):
        self.f, self.told, self.hold, self.writes, self.crashes = f, [], {}, set(), set()
        self.holding = set()
        self.asks = [("Which grid?", kind)]
        f.approve_design()

        async def planner(client, text, tools):
            n = planners(f)
            self.told.append((n, text))
            if "Which grid?" not in text and n == 1:
                await tools.ask_batch([{"question": q, "why": "w", "suggested_answer": "a", "kind": k} for q, k in self.asks])
            if n in self.crashes:
                raise RuntimeError("the worker is gone")
            if n in self.hold:
                self.holding.add(n)
                await hold_open(self.hold[n])
            if n in self.writes:
                await tools.plan_write(PLAN)
        f.script.on["planner"] = planner
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)

    def start(self):
        self.f.ok(self.f.c.put(f"{self.f.p}/autonomy", json={"autonomy": "autonomous"}))
        self.go_on()

    def go_on(self):
        self.f.c.portal.call(self.f.c.app.state.flow.go_on)

    def quiet(self):
        runs, flow = self.f.c.app.state.runs, self.f.c.app.state.flow
        until(lambda: not flow.background and not runs.role_busy("demo", "planner", or_idle=True),
              "no planner and nothing in the background", wait_s=60)

    def given_up(self):
        until(lambda: rows(self.f, "autopilot gave up"), "moshpit did not give up", wait_s=60)
        self.quiet()

    def prompts(self):
        return [t for _, t in self.told if "Build planning for project" in t]

    def question(self):
        [q] = self.f.sql("SELECT id, mode, status FROM approval WHERE gate = 'stuck'")  # no copy is raised
        return q

    def answer(self, text):
        self.f.ok(self.f.decide(self.question()["id"], "answer", answer=text))

    def stands(self):
        with self.f.c.app.state.flow.conn() as c:
            return autopilot.gave_up(c, "demo", "planning")


@pytest.fixture
def person(flow, monkeypatch):
    """The question is the person's: a kind that only the owner answers."""
    return Project(flow, monkeypatch, "goal_change")


@pytest.fixture
def lead(flow, monkeypatch):
    return Project(flow, monkeypatch, "how")


def test_each_later_planner_is_told_the_question_and_its_suggestion(person):
    p = person
    p.start()
    p.given_up()
    assert p.question()["status"] == "open" and p.question()["mode"] == "human"
    first, *later = p.prompts()
    assert AGAIN not in first and len(later) == 2
    for text in later:
        assert "Q-1: Which grid?" in text and 'Go on with the suggestion "a", ' + AGAIN in text
    assert len(tries(p.f)) == 3
    assert rows(p.f, "autopilot gave up")[0][1]["reason"] == "the planner's turn ended without a plan"  # not the lead's


@pytest.mark.parametrize("during", [1, 2, 3])
def test_a_different_answer_reaches_the_running_planner_and_every_later_one(person, during):
    p = person
    p.hold[during] = gate = threading.Event()
    p.start()
    until(lambda: during in p.holding, "the held planner", wait_s=60)
    p.answer("b")
    gate.set()
    p.given_up()
    assert any(n == during and "Answer to Q-1 (Which grid?): b" in t for n, t in p.told)
    assert not any(AGAIN in t for t in p.prompts()[during:])  # an answered one is not listed as open
    assert ["Which grid? -> b" in t for t in p.prompts()] == [False] * during + [True] * (3 - during)
    assert len(tries(p.f)) == 3


def test_the_suggestion_as_answer_is_in_the_next_prompt(person):
    p = person
    p.hold[2] = gate = threading.Event()
    p.start()
    until(lambda: 2 in p.holding, "the held planner", wait_s=60)
    p.answer("a")
    gate.set()
    p.given_up()
    assert not any("Answer to Q-1" in t for _, t in p.told)
    assert "Which grid? -> a" in p.prompts()[2]


def test_a_persons_different_answer_after_a_give_up_starts_one_planner(person):
    p = person
    p.writes = {4}
    p.start()
    p.given_up()
    p.answer("b")
    until(lambda: planners(p.f) == 4, "the answer started no planner", wait_s=30)
    p.quiet()
    assert planners(p.f) == 4 and not p.stands()
    assert "Which grid? -> b" in p.prompts()[3]
    assert "replan" not in p.prompts()[3]  # there is no plan yet


def test_the_suggestion_after_a_give_up_starts_nothing(person):
    p = person
    p.start()
    p.given_up()
    p.answer("a")
    p.go_on()
    p.quiet()
    assert planners(p.f) == 3 and p.stands()


def test_the_leads_question_holds_the_step_and_is_no_try(lead):
    p = lead
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    p.go_on()
    p.quiet()
    assert p.question()["mode"] == "lead"
    assert planners(p.f) == 1 and tries(p.f) == []
    assert (card(p.f)["title"], card(p.f)["detail"]) == ("The lead is deciding", "The planner's question waits for the lead.")


def lead_agent(p):
    [agent] = p.f.sql("SELECT a.id FROM agent a JOIN project p ON p.id = a.project_id WHERE a.role_id = p.lead_role")
    return agent["id"]


def decides(p, kind, text, aid=None):
    flow = p.f.c.app.state.flow
    aid, agent = aid or p.question()["id"], lead_agent(p)

    async def decide():
        with flow.conn() as c:
            approvals.decide(c, flow.bus, "demo", aid, "answer", decider_kind=kind, decider_id=agent,
                             answer=text, reason="r", note="r", effects=functools.partial(flow.after_decision, c))
    p.f.c.portal.call(decide)


@pytest.mark.parametrize("text", ["a", "b"])
def test_the_leads_answer_lets_the_next_planner_start(lead, text):
    p = lead
    p.writes = {2}
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    decides(p, "lead", text)
    p.go_on()
    until(lambda: planners(p.f) == 2, "no planner after the answer", wait_s=30)
    p.quiet()
    assert f"Which grid? -> {text}" in p.prompts()[1]


@pytest.mark.parametrize("kind", ["lead", "mcp"])
def test_an_agents_answer_does_not_lift_a_give_up(lead, kind):
    p = lead
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    p.f.c.portal.call(autopilot.give_up, p.f.c.app.state.flow, "demo", "planning", "the planner failed", 3)
    decides(p, kind, "b")
    p.go_on()
    p.quiet()
    assert planners(p.f) == 1 and p.stands()


@pytest.mark.parametrize("note, starts", [("Use two columns.", 1), ("", 0)])
def test_dismissing_the_question_after_a_give_up_starts_a_planner_only_with_a_note(person, note, starts):
    p = person
    p.writes = {4}
    p.start()
    p.given_up()
    p.f.ok(p.f.decide(p.question()["id"], "reject", note=note))
    p.go_on()
    p.quiet()
    assert planners(p.f) == 3 + starts and p.stands() is (not starts)


def test_the_leads_question_holds_nothing_once_there_is_a_plan(lead):
    p = lead
    p.writes = {1}
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    assert p.question()["mode"] == "lead"
    with p.f.c.app.state.flow.conn() as c:
        assert autopilot.open_question(c, "demo", "planner") is None


@pytest.mark.parametrize("text, starts", [("b", 1), ("a", 0)])
def test_a_persons_different_answer_to_the_planners_po_question_starts_it_too(person, text, starts):
    p = person
    p.writes = {4}
    p.start()
    p.given_up()
    [run] = p.f.sql("SELECT r.id, r.agent_id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                    " WHERE a.role_id = 'planner' ORDER BY r.rowid DESC LIMIT 1")
    asked = p.f.c.app.state.flow.ask_po("demo", run["agent_id"], run["id"], None, "planner", "Which colour?", "c",
                                        ["a", "b"], "a", False, None)
    p.f.ok(p.f.decide(asked["approval"]["id"], "answer", answer=text))
    p.go_on()
    p.quiet()
    assert planners(p.f) == 3 + starts and p.stands() is (not starts)


def test_another_roles_list_question_is_not_the_planners(person):
    p = person
    [run] = p.f.sql("SELECT r.id, r.agent_id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                    " WHERE a.role_id = 'architect' LIMIT 1")
    with p.f.c.app.state.flow.conn() as c:
        [other] = questions.raise_batch(c, p.f.c.app.state.flow.bus, "demo", [
            {"question": "Which colour?", "why": "w", "suggested_answer": "red", "options": [], "kind": "goal_change"}],
            role="architect", agent_id=run["agent_id"], run_id=run["id"], task_id=None)
    p.start()
    p.given_up()
    assert not any("Which colour?" in t for t in p.prompts())
    p.f.ok(p.f.decide(other["id"], "answer", answer="blue"))
    p.go_on()
    p.quiet()
    assert planners(p.f) == 3 and p.stands()


def test_a_replan_is_not_given_the_open_questions(person):
    p = person
    p.writes = {1}
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    p.f.ok(p.f.post("/planning/start", {"note": "Add a settings page."}), 201)
    until(lambda: len(p.prompts()) == 2, "the replan", wait_s=30)
    p.quiet()
    assert "The PO asks for this replan" in p.prompts()[1] and AGAIN not in p.prompts()[1]


def two_questions(p):
    return [r["id"] for r in p.f.sql("SELECT id FROM approval WHERE gate = 'stuck' ORDER BY rowid")]


@pytest.mark.parametrize("first, by", [("how", "lead"), ("goal_change", "human")])
@pytest.mark.parametrize("then", ["answers with the suggestion", "hands it to the person"])
def test_no_planner_starts_while_the_lead_has_another_question(lead, first, by, then):
    p = lead
    p.asks = [("Which grid?", first), ("Which font?", "how")]
    p.writes = {2}
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    grid, font = two_questions(p)
    if by == "lead":
        decides(p, "lead", "b", grid)
    else:
        p.f.ok(p.f.decide(grid, "answer", answer="b"))
    p.go_on()
    p.quiet()
    assert planners(p.f) == 1 and tries(p.f) == []

    flow = p.f.c.app.state.flow
    if then == "answers with the suggestion":
        decides(p, "lead", "a", font)
    else:
        async def escalate():
            with flow.conn() as c:
                approvals.escalate(c, flow.bus, "demo", font, decider_id=lead_agent(p), note="for the owner")
        p.f.c.portal.call(escalate)
    p.go_on()
    until(lambda: planners(p.f) == 2, "no planner once the lead has none left", wait_s=30)
    p.quiet()
    assert planners(p.f) == 2
    first_prompt = next(t for n, t in p.told if n == 2)  # the kept answer goes with the start, not after it
    assert "Build planning for project" in first_prompt and "Answer to Q-1 (Which grid?): b" in first_prompt


@pytest.mark.parametrize("first_by", ["human", "lead"])
def test_a_person_who_changes_an_answer_after_a_give_up_starts_a_planner(lead, first_by):
    p = lead
    if first_by == "human":
        p.asks = [("Which grid?", "goal_change")]
    if first_by == "human":
        p.start()
        p.given_up()
        p.answer("a")
    else:
        p.start()
        until(lambda: p.told, "the first planner", wait_s=30)
        p.quiet()
        p.f.c.portal.call(autopilot.give_up, p.f.c.app.state.flow, "demo", "planning", "the planner failed", 3)
        decides(p, "lead", "a")
    p.go_on()
    p.quiet()
    before = planners(p.f)
    assert p.stands()
    p.writes = {before + 1}
    [made] = [d for d in p.f.get("/inbox").json()["decisions"] if d["approval_id"] == p.question()["id"]]
    same = p.f.ok(p.f.post(f"/decisions/{made['id']}/override", {"answer": "a"}), 201)
    p.go_on()
    p.quiet()
    assert planners(p.f) == before and p.stands()  # the same answer again is no change
    p.f.ok(p.f.post(f"/decisions/{same['id']}/override", {"answer": "b"}), 201)
    until(lambda: planners(p.f) == before + 1, "the changed answer started no planner", wait_s=30)
    p.quiet()
    assert not p.stands()


def test_a_crash_while_the_lead_has_the_question_is_no_try(lead):
    p = lead
    p.crashes = {1}
    p.start()
    until(lambda: p.told, "the first planner", wait_s=30)
    p.quiet()
    p.go_on()
    p.quiet()
    assert planners(p.f) == 1 and tries(p.f) == []


def asks_each_time(p, path=""):
    """A planner that asks a new question in every run and writes no plan."""
    async def planner(client, text, tools):
        p.told.append((planners(p.f), text))
        if "Build planning for project" in text:
            n = planners(p.f)
            await tools.ask_batch([{"question": f"Question {n}?{path}", "why": "w", "suggested_answer": "a", "kind": "how"}])
    p.f.script.on["planner"] = planner


def run_asked_and_over(p, n):
    until(lambda: len(two_questions(p)) == n, f"question {n}", wait_s=60)
    p.quiet()
    p.go_on()
    p.quiet()
    assert planners(p.f) == n  # no start while the answer is open
    return two_questions(p)[-1]


def test_a_planner_that_asks_a_new_question_each_time_is_given_up_after_six_runs(lead):
    p = lead
    asks_each_time(p, " See /home/someone/notes.txt")
    p.start()
    for n in range(1, 7):
        last = run_asked_and_over(p, n)
        assert len(tries(p.f)) == max(0, n - 3) and not p.stands()
        decides(p, "lead", "b", last)
        p.go_on()
    p.given_up()
    assert planners(p.f) == 6
    assert len(rows(p.f, "autopilot waited for the lead")) == 3
    detail = card(p.f)["detail"]
    assert card(p.f)["title"] == "moshpit stopped trying"
    assert "no plan in 6 runs" in detail and "Q-6 Question 6?" in detail and "/home/someone" not in detail

    p.f.ok(p.f.post("/planning/start"), 201)  # a person's start: three runs are free again
    run_asked_and_over(p, 7)
    assert len(tries(p.f)) == 3 and len(rows(p.f, "autopilot waited for the lead")) == 4


def test_a_cleared_give_up_frees_three_runs_again(lead):
    p = lead
    asks_each_time(p)
    with p.f.c.app.state.flow.conn() as c:
        for i in range(3):
            autopilot.try_failed(c, "demo", "planning", f"A-02.{90 + i}", "the run failed")
        autopilot.person_started_planning(c, "demo", "alex")
        c.commit()
    p.start()
    run_asked_and_over(p, 1)
    assert len(rows(p.f, "autopilot waited for the lead")) == 1 and len(tries(p.f)) == 3


@pytest.mark.parametrize("text, runs", [("b", 4), ("a", 3)])
def test_a_persons_different_answer_after_the_last_try_lifts_it_before_moshpit_gave_up(person, text, runs):
    """The third planner asks a blocking question: the step is held, so no give-up is recorded yet."""
    p = person

    async def planner(client, sent, tools):
        p.told.append((planners(p.f), sent))
        if "Build planning for project" not in sent:
            return
        if planners(p.f) == 3:
            await tools.ask_po("Which colour?", "c", ["a", "b"], "a", True, "legal", why="The colour decides the label.",
                               option_effects=["a: ship the a label.", "b: ship the b label."])
            await tools.done("I go on when you answer", [])
        elif planners(p.f) == 4:
            await tools.plan_write(PLAN)
    p.f.script.on["planner"] = planner

    def open_question():
        return p.f.sql("SELECT id FROM approval WHERE gate = 'question' AND status = 'open'")
    p.start()
    until(lambda: open_question() and len(tries(p.f)) == 3, "the third try and its question", wait_s=60)
    p.quiet()
    assert planners(p.f) == 3 and not p.stands()
    p.f.ok(p.f.decide(open_question()[0]["id"], "answer", answer=text))
    p.go_on()
    p.quiet()
    assert planners(p.f) == runs and p.stands() is (runs == 3)
    if runs == 3:
        assert card(p.f)["title"] == "moshpit stopped trying" and "with its question still open" in card(p.f)["detail"]


@pytest.mark.parametrize("note, starts", [("Two columns.", 1), ("", 0)])
def test_the_same_answer_with_a_new_note_counts_as_a_change(person, note, starts):
    p = person
    p.writes = {4}
    p.start()
    p.given_up()
    p.answer("a")
    p.go_on()
    p.quiet()
    [made] = [d for d in p.f.get("/inbox").json()["decisions"] if d["approval_id"] == p.question()["id"]]
    p.f.ok(p.f.post(f"/decisions/{made['id']}/override", {"answer": "a", "note": note}), 201)
    p.go_on()
    p.quiet()
    assert planners(p.f) == 3 + starts
    assert any(n == 4 and note in t for n, t in p.told) is bool(starts)


def test_at_the_sixth_run_a_persons_answer_counts_although_the_lead_still_has_one(lead):
    p = lead

    async def planner(client, text, tools):
        p.told.append((planners(p.f), text))
        n = planners(p.f)
        if "Build planning for project" not in text:
            return
        if n == 7:
            await tools.plan_write(PLAN)
            return
        asks = [(f"Question {n}?", "how")] + [("Which colour?", "goal_change")] * (n == 6)
        await tools.ask_batch([{"question": q, "why": "w", "suggested_answer": "a", "kind": k} for q, k in asks])
    p.f.script.on["planner"] = planner
    p.start()
    for n in range(1, 6):
        decides(p, "lead", "b", run_asked_and_over(p, n))
        p.go_on()
    until(lambda: len(two_questions(p)) == 7, "the sixth run's two questions", wait_s=60)
    p.quiet()
    led, mine = two_questions(p)[-2:]
    p.f.ok(p.f.decide(mine, "answer", answer="b"))
    p.go_on()
    p.quiet()
    assert planners(p.f) == 6 and not p.stands()  # the lead still has one
    decides(p, "lead", "b", led)
    p.go_on()
    until(lambda: planners(p.f) == 7, "no planner after both answers", wait_s=30)
    p.quiet()
    assert not p.stands()


def test_a_replan_for_an_answer_starts_no_planner_while_a_give_up_stands(lead):
    p = lead
    p.f.c.portal.call(autopilot.give_up, p.f.c.app.state.flow, "demo", "planning", "the planner failed", 3)
    p.f.ok(p.f.c.put(f"{p.f.p}/autonomy", json={"autonomy": "autonomous"}))  # only there a give-up holds the note
    flow = p.f.c.app.state.flow
    aid = flow.ask_po("demo", "A-01", "A-01.1", None, "lead", "Which size?", "", [], "small", False, "legal")["approval"]["id"]
    p.f.ok(p.f.decide(aid, "answer", answer="large"))
    p.f.c.portal.call(flow.replan, "demo", "A-01", aid, "Use the large size.")
    p.quiet()
    p.go_on()
    p.quiet()
    assert planners(p.f) == 0 and p.stands()

    p.f.ok(p.f.post("/planning/start"), 201)  # the person's own start takes the note along
    until(lambda: any("Use the large size." in t for _, t in p.told), "the planner has the note")
