"""A person's "Plan this now" on a milestone kept for later: the planner run told of it may fill that milestone, and may
make no other new one until it has its items. A run that writes nothing leaves the milestone kept. Fake planner, real
plan write."""

import pytest

from moshpit import notes
from moshpit.flow import plan, plan_scope
from moshpit.gates.errors import GateError
from tests.test_task_order_move import PLAN, planned  # noqa: F401  (fixture)

GOAL = "Find a ticket."
NOTE = "Search\nFind a ticket.\n- By word"
PAGE = {"sec-fetch-site": "same-origin"}  # moshpit's own page


def milestone(mid, item="R-9", name="Search", **more):
    return {"id": mid, "name": name, "items": [{"id": item, "title": "By word", "spec": "1. A word finds it.",
                                                "tasks": [{"title": f"search {item}", "owns": [f"{item}.py"]}]}], **more}


@pytest.fixture
def kept(planned):  # noqa: F811
    r = planned.c.post("/v1/projects/demo/roadmap/future", json={"name": "Search", "goal": GOAL, "features": ["By word"]})
    assert r.status_code == 201, r.text
    with planned.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'done'")
        c.commit()
    planned.c.portal.call(planned.c.app.state.runs.stop_role, "demo", "planner")  # the first planner's open run
    planned.mid = r.json()["id"]
    return planned


def planner_writes(f, *extras):
    """The planner's turn: one plan_write per extra milestone list, on top of the plan there is. Returns (prompts, answers)."""
    prompts, answers = [], []

    async def planner(client, text, tools):
        prompts.append(text)
        for more in extras:
            try:
                answers.append(await tools.plan_write({"milestones": PLAN["milestones"] + more}))
            except Exception as e:  # the agent reads a refusal and goes on
                answers.append(str(e))

    f.script.on["planner"] = planner
    return prompts, answers


def start(f, answers, n, **body):
    """A person's start, then wait for `n` answers and the end of the run."""
    r = f.post("/planning/start", json=body, headers=PAGE)
    assert r.status_code == 201, r.text
    f.until(lambda: len(answers) == n, "the planner wrote")
    f.until(lambda: f.run_idle(r.json()["id"]), "the planner's turn ended")
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")


def ask_and_leave_open(f, mid):
    """"Plan this now" with a planner that writes nothing: its run stays open, so the next start goes to it."""
    prompts, _ = planner_writes(f)
    r = f.post("/planning/start", json={"note": NOTE, "milestone": mid}, headers=PAGE)
    assert r.status_code == 201, r.text
    run = r.json()["id"]
    f.until(lambda: prompts and not f.c.app.state.runs.turn_active("demo", run), "the planner's turn is over")
    assert f.get(f"/runs/{run}").json()["status"] == "running"
    return run


def set_slots(f, n):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = ? WHERE id = 'demo'", (n,))  # 0: every start is queued
        c.commit()
    f.c.portal.call(f.c.app.state.runs.wake_queue)


def phases(f):
    return {p["id"]: p for p in f.get("/roadmap/view").json()["phases"]}


def test_the_planner_fills_the_kept_milestone(kept):
    f, mid = kept, kept.mid
    prompts, answers = planner_writes(f, [milestone(mid)])
    start(f, answers, 1, note=NOTE, milestone=mid)
    assert answers[0].startswith("ok. Created 1 task"), answers
    assert mid in prompts[0] and NOTE in prompts[0]
    got = phases(f)
    assert list(got) == ["M0", "M1", "M2", mid]
    assert not got[mid]["future"] and [i["id"] for i in got[mid]["items"]] == ["R-9"]
    assert got[mid]["name"] == "Search" and got[mid]["goal"] == GOAL


def test_no_second_milestone_is_made_for_it(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [milestone("M9")], [milestone(mid), milestone("M9", item="R-10")], [milestone(mid)])
    start(f, answers, 3, note=NOTE, milestone=mid)
    for refused in answers[:2]:
        assert "asked for the kept milestone" in refused and "leave other work out" in refused, answers
    assert answers[2].startswith("ok."), answers
    assert list(phases(f)) == ["M0", "M1", "M2", mid]


def test_a_run_that_writes_nothing_leaves_the_milestone_to_start_again(kept):
    f, mid = kept, kept.mid
    prompts, answers = planner_writes(f)

    async def fails(client, text, tools):
        prompts.append(text)
        raise RuntimeError("the model is gone")

    f.script.on["planner"] = fails
    r = f.post("/planning/start", json={"note": NOTE, "milestone": mid}, headers=PAGE)
    assert r.status_code == 201, r.text
    f.until(lambda: prompts, "the planner got it")
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")
    got = phases(f)[mid]
    assert got["future"] and got["goal"] == GOAL and got["features"] == ["By word"]
    _, answers = planner_writes(f, [milestone(mid)])
    start(f, answers, 1, note=NOTE, milestone=mid)
    assert answers[0].startswith("ok."), answers


def test_the_answer_to_its_question_still_fills_it(kept):
    """The planner asks and ends; the answer starts a new run, which goes on with the person's request."""
    f, mid = kept, kept.mid
    prompts, answers = [], []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.ask_po("Which search?", "An invented toy.", ["Word", "Date"], "Word", False, "legal",
                               why="The answer decides what the search looks for.",
                               option_effects=["Word: search by word.", "Date: search by date."])
        else:
            answers.append(await tools.plan_write({"milestones": PLAN["milestones"] + [milestone(mid)]}))

    f.script.on["planner"] = planner
    r = f.post("/planning/start", json={"note": NOTE, "milestone": mid}, headers=PAGE)
    assert r.status_code == 201, r.text
    f.until(lambda: f.run_idle(r.json()["id"]), "the planner asked")
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")
    question, = [a for a in f.approvals("question") + f.approvals("stuck") if a["payload"].get("number")
                 or a["gate"] == "question"]
    f.ok(f.decide(question["id"], "answer", answer="By word"))
    f.until(lambda: answers, "the next planner wrote")
    assert answers[0].startswith("ok.") and "to be planned" in prompts[-1], answers


def test_a_planner_not_told_of_it_is_not_bound_by_it(kept):
    """A lead's replan or a kept note after a failed run: its new work must not land in the kept milestone."""
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [])
    start(f, answers, 1, note=NOTE, milestone=mid)
    prompts, answers = planner_writes(f, [milestone(mid)], [milestone("M9")])
    f.c.portal.call(f.c.app.state.flow.start_planning, "demo", "The lead's note.")
    f.until(lambda: len(answers) == 2, "the planner wrote")
    assert "kept for later" in answers[0] and answers[1].startswith("ok."), answers
    assert "to be planned" not in prompts[0] and phases(f)[mid]["future"]


def test_plan_more_work_without_it_takes_it_back_from_the_open_run(kept):
    f, mid = kept, kept.mid
    ask_and_leave_open(f, mid)
    prompts, answers = planner_writes(f, [milestone(mid)], [milestone("M9")])
    start(f, answers, 2, note="Something else")
    assert "kept for later" in answers[0], answers
    assert answers[1].startswith("ok."), answers  # a new milestone is made again as before
    assert phases(f)[mid]["future"] and "to be planned" not in prompts[0]


@pytest.mark.parametrize("how", ["resumed", "handed off"])
def test_a_planner_that_goes_on_from_it_still_fills_it(kept, how):
    f, mid = kept, kept.mid
    first = ask_and_leave_open(f, mid)
    _, answers = planner_writes(f, [milestone(mid)])
    mgr = f.c.app.state.runs
    if how == "resumed":
        f.c.portal.call(mgr.stop_role, "demo", "planner")
        f.c.portal.call(mgr.resume_run, "demo", first, "Go on.")
    else:
        f.c.portal.call(mgr.handoff_now, "demo", first, lambda: "Where I stand.")
    f.until(lambda: answers, "the planner that goes on wrote")
    column = "resumed_from" if how == "resumed" else "handoff_from"
    assert f.sql(f"SELECT 1 FROM run WHERE {column} = ?", first)
    assert answers[0].startswith("ok."), answers


def test_a_second_ask_keeps_the_first(kept):
    """The second goes to the planner run that is still open: it is told of both."""
    f, mid = kept, kept.mid
    second = f.c.post("/v1/projects/demo/roadmap/future", json={"name": "Numbers", "goal": GOAL}).json()["id"]
    idle = ask_and_leave_open(f, mid)
    prompts, answers = planner_writes(f, [milestone(mid), milestone(second, item="R-10", name="Numbers")])
    start(f, answers, 1, note="Numbers", milestone=second)
    assert answers[0].startswith("ok."), answers
    assert f"id {mid} " in prompts[0] and f"id {second} " in prompts[0] and idle
    assert not phases(f)[mid]["future"] and not phases(f)[second]["future"]


def test_a_renamed_milestone_is_refused_with_its_name(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [milestone(mid, name="Old name")])
    start(f, answers, 1, note=NOTE, milestone=mid)
    assert 'name "Search"' in answers[0] and "another id" not in answers[0], answers


def test_a_start_from_elsewhere_does_not_take_it_back(kept):
    f, mid = kept, kept.mid
    ask_and_leave_open(f, mid)
    _, answers = planner_writes(f, [milestone(mid)])
    assert f.post("/planning/start", json={"note": "Go on."}).status_code == 201
    f.until(lambda: answers, "the planner wrote")
    assert answers[0].startswith("ok."), answers


def test_the_answer_sent_to_another_open_planner_takes_the_request_with_it(kept):
    f, mid = kept, kept.mid
    prompts, answers = [], []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.ask_po("Which search?", "An invented toy.", ["Word", "Date"], "Word", False, "legal",
                               why="The answer decides what the search looks for.",
                               option_effects=["Word: search by word.", "Date: search by date."])
        elif "Answer: By word" in text:
            answers.append(await tools.plan_write({"milestones": PLAN["milestones"] + [milestone(mid)]}))

    f.script.on["planner"] = planner
    r = f.post("/planning/start", json={"note": NOTE, "milestone": mid}, headers=PAGE)
    f.until(lambda: f.run_idle(r.json()["id"]), "the planner asked")
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")
    f.c.portal.call(f.c.app.state.flow.start_planning, "demo", "Other work.")  # stays open, not told
    f.until(lambda: len(prompts) == 2, "the other planner is at work")
    f.until(lambda: not any(lv.turn_active for lv in f.c.app.state.runs.live.values()), "its turn is over")
    question, = [a for a in f.approvals("question") + f.approvals("stuck")
                 if a["gate"] == "question" or a["payload"].get("number")]
    f.ok(f.decide(question["id"], "answer", answer="By word"))
    f.until(lambda: answers, "the open planner wrote")
    assert answers[0].startswith("ok."), answers


@pytest.mark.parametrize("target, code", [("M0", "MILESTONE_STARTED"), ("M77", "NOT_FOUND")])
def test_only_a_kept_milestone_is_planned_this_way(kept, target, code):
    r = kept.post("/planning/start", json={"note": NOTE, "milestone": target}, headers=PAGE)
    assert r.json()["error"]["code"] == code, r.text


def test_only_moshpits_page_asks_for_a_kept_milestone(kept):
    r = kept.post("/planning/start", json={"note": NOTE, "milestone": kept.mid})
    assert r.status_code == 403, r.text


def test_a_milestone_emptied_again_keeps_no_after(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [milestone(mid, after=["R-1"])])
    start(f, answers, 1, note=NOTE, milestone=mid)
    assert phases(f)[mid]["after"] == ["R-1"], answers
    emptied = PLAN["milestones"] + [{"id": mid, "name": "Search", "after": ["R-1"], "items": []}]

    async def cut(client, text, tools):
        answers.append(await tools.plan_write({"milestones": emptied, "remove": ["R-9"]}))

    answers = []
    f.script.on["planner"] = cut
    start(f, answers, 1, note="Cut it.")
    got = phases(f)[mid]
    assert got["future"] and got["after"] == [], got


def test_a_queued_start_fills_it_once_the_planner_has_run(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [milestone(mid)])
    set_slots(f, 0)
    r = f.post("/planning/start", json={"note": NOTE, "milestone": mid}, headers=PAGE)
    assert r.status_code == 201 and r.json()["state"] == "queued", r.text
    assert phases(f)[mid]["future"]
    set_slots(f, 6)
    f.until(lambda: answers, "the planner wrote")
    assert answers[0].startswith("ok."), answers
    assert not phases(f)[mid]["future"]


def test_a_plan_that_only_names_it_does_not_move_it(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [])

    async def names_it(client, text, tools):
        empty = {"id": mid, "name": "Search", "items": []}
        answers.append(await tools.plan_write({"milestones": [empty] + PLAN["milestones"]}))

    f.script.on["planner"] = names_it
    start(f, answers, 1, note=NOTE, milestone=mid)
    assert list(phases(f)) == ["M0", "M1", "M2", mid] and answers[0].startswith("ok."), answers
    assert [r["position"] for r in f.sql("SELECT position FROM milestone WHERE id = ?", mid)] == [3]


def test_once_filled_the_same_planner_may_make_new_milestones(kept):
    f, mid = kept, kept.mid
    _, answers = planner_writes(f, [milestone(mid)], [milestone(mid), milestone("M9", item="R-10")])
    start(f, answers, 2, note=NOTE, milestone=mid)
    assert all(a.startswith("ok.") for a in answers), answers


def test_a_start_with_no_text_of_its_own_keeps_it(kept):
    f, mid = kept, kept.mid
    ask_and_leave_open(f, mid)
    _, answers = planner_writes(f, [milestone("M9")], [milestone(mid)])
    r = f.post("/planning/start", headers=PAGE)  # "Start planning" sends no body
    assert r.status_code == 201, r.text
    f.until(lambda: len(answers) == 2, "the planner wrote")
    assert "asked for the kept milestone" in answers[0], answers
    assert answers[1].startswith("ok."), answers


@pytest.mark.parametrize("sent", ["a new milestone", "the kept one under another name"])
def test_a_write_that_may_change_only_some_items_is_not_sent_to_the_kept_milestone(kept, sent):
    """An accepted chat card limits its write: this is outside it, whatever was asked for meanwhile."""
    f, mid = kept, kept.mid
    new = {"id": "M9", "name": "x", "items": []} if sent == "a new milestone" else {"id": mid, "name": "x", "items": []}
    with f.c.app.state.flow.conn() as c, pytest.raises(GateError) as refused:
        plan_scope.merge(c, "demo", {"milestones": [new]}, plan_scope.Scope(), item_done=plan.item_done,
                         norm=plan._norm, fill={mid: "Search"})
    assert "outside what was accepted" in refused.value.message


def test_ticked_notes_alone_take_it_back(kept):
    f, mid = kept, kept.mid
    ask_and_leave_open(f, mid)
    with f.c.app.state.flow.conn() as c:
        notes.add(c, "demo", "Something else", "/p/demo", "po", "n1")
        c.commit()
    _, answers = planner_writes(f, [milestone("M9")])
    r = f.post("/planning/start", json={"note_ids": ["n1"]}, headers=PAGE)
    assert r.status_code == 201, r.text
    f.until(lambda: answers, "the planner wrote")
    assert answers[0].startswith("ok."), answers
