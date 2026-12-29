"""The lead may send the same spec back three times, however many specs it rejects. Then moshpit
starts no planner for a rejected spec, says why once and waits for a person. A person's decision, or every spec
approved, starts the count anew."""

import asyncio
import re
import subprocess
import sys
from functools import partial

import pytest

from moshpit import stops
from moshpit.flow import autopilot
from moshpit.gates import approvals
from tests.flow_env import make_api
from tests.test_autopilot_advance import advance, auto, flow, rows, told  # noqa: F401
from tests.test_autopilot_planning import build, busy_planner, card, over, planners  # noqa: F401
from tests.test_approvals import set_rules

FOUR = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": f"R-{n}", "title": f"Part {n}", "spec": f"Context: a toy.\n\n1. Part {n} works.",
     "tasks": [{"title": f"Build part {n}", "owns": [f"p{n}.py"], "description": "Write it.", "role": "backend-dev"}]}
    for n in range(1, 5)]}]}


def writer(f, words_only=()):
    """A planner that writes the four specs, and on a note writes the named ones anew."""
    written = {}

    async def planner(client, text, tools):
        named = re.findall(r"rejected the spec of (R-\d)", text)
        if set(named) & set(words_only):
            return
        for n in named:
            written[n] = written.get(n, 1) + 1
        items = [{**i, "spec": i["spec"] + f"\n{written[i['id']]}. Again."} if i["id"] in written else i
                 for i in FOUR["milestones"][0]["items"]]
        await tools.plan_write({"milestones": [{**FOUR["milestones"][0], "items": items}]})
    f.script.on["planner"] = planner


def planned_project(f, gates=4):
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")
    writer(f)
    advance(f)
    f.until(lambda: len(f.approvals("spec")) == gates, "spec gates")
    over(f)


def gate(f, item):
    """The open spec gate of an item."""
    return next(a["id"] for a in f.approvals("spec") if a["payload"]["item_id"] == item and a["status"] == "open")


def lead_decides(f, aid, decision):
    engine = f.c.app.state.runs.gate
    lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(engine.decide, aid, decision, "Too wide", lead, project_id="demo"))


def rejected(f, item, by_lead=True):
    """Reject, and wait for what follows: the planner of the note, if one starts."""
    if by_lead:
        lead_decides(f, gate(f, item), "reject")
    else:
        f.ok(f.decide(gate(f, item), "reject", note="Too wide"))
    f.c.portal.call(asyncio.sleep, 0.3)
    over(f)


def rounds(f):
    with f.c.app.state.flow.conn() as c:
        return approvals.lead_spec_rounds(c, "demo")[0]


def gave_up(f):
    return [(s, d["reason"]) for s, d in rows(f, "autopilot gave up")]


def test_the_third_round_starts_no_planner_and_waits_for_a_person(build):
    f = build
    planned_project(f)
    for n in (1, 2):
        rejected(f, "R-1")
        assert rounds(f) == n and planners(f) == 1 + n and gave_up(f) == []
    rejected(f, "R-1")
    f.until(lambda: gave_up(f), "gave up")
    rejected(f, "R-2")  # of the first writing: no new round, and nothing more is said
    assert planners(f) == 3 and rounds(f) == 3
    assert [s for s, _ in gave_up(f)] == ["spec_review"]
    assert all(x in gave_up(f)[0][1] for x in ("3 times", "R-1", "Too wide"))
    f.until(lambda: told(f), "lead told")
    steps(f, 3)  # what the lead rejected out is not asked of the planner again
    assert len(gave_up(f)) == 1 and rows(f, "autopilot try failed") == [] and planners(f) == 3
    a = card(f)
    assert a["title"] == "moshpit stopped trying" and a["item"] == "R-1"
    assert "3 times" in a["detail"] and "R-1, R-2" in a["detail"]


@pytest.mark.parametrize("rewrites", [True, False])
def test_several_specs_sent_back_in_one_pass_are_one_round(build, rewrites):
    f = build
    planned_project(f)
    if not rewrites:
        writer(f, words_only=("R-1", "R-2", "R-3"))
    for item in ("R-1", "R-2", "R-3"):
        rejected(f, item)
    assert rounds(f) == 1 and planners(f) > 1 and gave_up(f) == []
    with f.c.app.state.flow.conn() as c:  # a spec written anew is no longer sent back
        assert approvals.specs_sent_back(c, "demo") == ([] if rewrites else ["R-1", "R-2", "R-3"])


@pytest.mark.parametrize("person", ["rejects", "starts planning"])
def test_what_a_person_decides_starts_the_count_anew(build, person):
    f = build
    planned_project(f)
    rejected(f, "R-1")
    rejected(f, "R-1")
    if person == "rejects":
        rejected(f, "R-1", by_lead=False)
    else:
        f.ok(f.post("/planning/start"), 201)
        over(f)
    before = planners(f)
    rejected(f, "R-2")
    assert rounds(f) == 1 and planners(f) == before + 1 and gave_up(f) == []
    assert card(f)["title"] != "moshpit stopped trying"


def test_when_every_spec_is_approved_the_next_planning_starts_at_zero(build):
    f = build
    planned_project(f)
    rejected(f, "R-1")
    rejected(f, "R-1")
    for item in ("R-1", "R-2", "R-3"):
        lead_decides(f, gate(f, item), "approve")
    assert rounds(f) == 0  # no other spec was sent back
    lead_decides(f, gate(f, "R-4"), "approve")
    assert rounds(f) == 0
    f.c.portal.call(f.c.app.state.flow.start_planning, "demo", "rejected the spec of R-3")  # the next planning
    over(f)
    rejected(f, "R-3")
    assert rounds(f) == 1 and gave_up(f) == []


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_each_reject_reaches_a_planner(build, monkeypatch, off):
    f = build
    planned_project(f)
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    for _ in range(4):
        lead_decides(f, gate(f, "R-1"), "reject")
        f.until(lambda: any(a["payload"]["item_id"] == "R-1" and a["status"] == "open"
                            for a in f.approvals("spec")), "written again")
        f.until(lambda: not f.c.app.state.runs.role_busy("demo", "planner"), "turn over")
    assert sum("rejected the spec" in text for role, text in f.script.calls if role == "planner") == 4
    assert gave_up(f) == []
    assert card(f)["title"] != "moshpit stopped trying"


def test_a_note_that_still_waits_starts_no_planner_either(build):
    f = build
    planned_project(f)
    for _ in range(3):
        rejected(f, "R-1")
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO held_step (project_id, step, args, held_at) VALUES ('demo', 'planner_note',"
                  " '[\"demo\", \"An older note\"]', '2026-01-01')")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.deliver_planner_notes, "demo")
    assert planners(f) == 3


def test_the_rounds_survive_a_restart(tmp_path, repo, monkeypatch):
    async def nobody_calls():
        pass

    def server(first):
        client, f = make_api(tmp_path, repo, monkeypatch, existing_project=not first)
        client.app.state.flow.go_on = nobody_calls
        return client, f

    client, f = server(True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))
        planned_project(f)
        rejected(f, "R-1")
        rejected(f, "R-1")
    client, f = server(False)
    with client:
        writer(f)
        rejected(f, "R-1")
        f.until(lambda: gave_up(f), "gave up")
        assert rounds(f) == 3 and len(gave_up(f)) == 1


def test_a_rejected_scenario_set_is_not_a_rejected_spec(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")
        a = approvals.raise_gate(c, f.c.app.state.flow.bus, "demo", "spec", "Scenarios",
                                 payload={"kind": "scenarios", "item_id": "R-1"}).approval
        approvals.decide(c, f.c.app.state.flow.bus, "demo", a["id"], "reject", decider_kind="lead", decider_id="A-01",
                         note="Thin")
    assert rounds(f) == 0


@pytest.mark.parametrize("first", ["moshpit.digest", "moshpit.gates.approvals", "moshpit.flow.autopilot"])
def test_each_of_the_modules_that_import_each_other_can_be_imported_first(first):
    r = subprocess.run([sys.executable, "-c", f"import {first}"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def steps(f, times=1):
    """What the callers do after a run end and at each tick."""
    for _ in range(times):
        advance(f)
        f.c.portal.call(asyncio.sleep, 0.3)
        over(f)


def says(f):
    async def planner(client, text, tools):
        pass
    f.script.on["planner"] = planner


def writes_the_same(f):
    async def planner(client, text, tools):
        await tools.plan_write(FOUR)
    f.script.on["planner"] = planner


@pytest.mark.parametrize("planner", [says, writes_the_same])
def test_a_planner_that_leaves_a_rejected_spec_unchanged_gets_three_tries(build, planner):
    f = build
    planned_project(f)
    planner(f)
    rejected(f, "R-1")
    assert planners(f) == 2
    steps(f, 2)
    assert planners(f) == 4 and gave_up(f) == []
    steps(f, 3)
    assert planners(f) == 4 and [s for s, _ in gave_up(f)] == ["spec_review"]
    assert "R-1" in gave_up(f)[0][1] and "3 times" in gave_up(f)[0][1]
    f.until(lambda: told(f), "lead told")
    a = card(f)
    assert a["title"] == "moshpit stopped trying" and a["item"] == "R-1" and "without changing" in a["detail"]
    f.ok(f.post("/planning/start"), 201)
    over(f)
    assert card(f)["title"] != "moshpit stopped trying"
    steps(f)
    assert len(gave_up(f)) == 1 and planners(f) == 5  # the person's planner: theirs, not a try


def test_a_spec_whose_item_is_being_built_is_not_asked_for_again_meanwhile(build):
    f = build
    planned_project(f)
    writer(f, words_only=("R-2",))
    with f.c.app.state.flow.conn() as c:  # work of R-1 is under way
        c.execute("UPDATE task SET status = 'building' WHERE item_id = 'R-1'")
        c.commit()
    rejected(f, "R-1")
    rejected(f, "R-2")
    for _ in range(4):
        advance(f)
        over(f)
    reasons = [why for _, why in gave_up(f)]
    assert reasons and all("R-2" in why and "R-1" not in why for why in reasons)


@pytest.mark.parametrize("by_lead,said", [(True, "The lead agent"), (False, "The PO")])
def test_asking_again_names_who_rejected_the_spec(build, by_lead, said):
    f = build
    planned_project(f)
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
    f.script.on["planner"] = planner
    rejected(f, "R-1", by_lead)
    steps(f)
    assert len(prompts) == 2 and "still unchanged" in prompts[1]
    assert f"{said} rejected the spec of R-1" in prompts[1]


def test_a_spec_written_anew_is_no_try(build):
    f = build
    planned_project(f)
    rejected(f, "R-1")
    steps(f, 2)
    assert planners(f) == 2 and rows(f, "autopilot try failed") == []


def test_a_run_the_restart_cut_is_no_try(build):
    f = build
    planned_project(f)
    says(f)
    rejected(f, "R-1")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE run SET exit_reason = 'interrupted by restart' WHERE project_id = 'demo' AND rowid ="
                  " (SELECT MAX(rowid) FROM run)")
        c.commit()
    steps(f)
    assert planners(f) == 3 and rows(f, "autopilot try failed") == []


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_nobody_looks_at_an_unchanged_spec(build, monkeypatch, off):
    f = build
    planned_project(f)
    says(f)
    rejected(f, "R-1")
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    steps(f, 2)
    assert planners(f) == 2 and rows(f, "autopilot try failed") == []


@pytest.mark.parametrize("wait", ["a pause", "a note on its way"])
def test_an_unchanged_spec_waits_while_something_holds_it(build, monkeypatch, wait):
    f = build
    planned_project(f)
    says(f)
    rejected(f, "R-1")
    with f.c.app.state.flow.conn() as c:
        if wait == "a pause":
            c.execute("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('demo', '2026-01-01')"
                      " ON CONFLICT(project_id) DO UPDATE SET paused_at = excluded.paused_at")
        else:
            async def not_yet():
                pass
            # a run end delivers kept notes in the background, maybe only after this row is here: it stays on its way
            monkeypatch.setattr(f.c.app.state.flow, "deliver_all_planner_notes", not_yet)
            c.execute("INSERT INTO held_step (project_id, step, args, held_at) VALUES ('demo', 'planner_note',"
                      " '[\"demo\", \"An older note\"]', '2026-01-01')")
        c.commit()
    steps(f, 2)
    assert planners(f) == 2 and rows(f, "autopilot try failed") == []


def test_a_planner_still_at_work_is_no_try(build):
    f = build
    planned_project(f)
    release = busy_planner(f)
    lead_decides(f, gate(f, "R-1"), "reject")
    f.until(lambda: planners(f) == 2, "the planner of the note")
    advance(f)
    assert rows(f, "autopilot try failed") == []
    release.set()
    over(f)


def test_rounds_that_are_used_up_are_no_tries_before_the_notice_is_written(build, monkeypatch):
    f = build
    planned_project(f)

    async def not_yet(pid, reason):
        pass
    monkeypatch.setattr(f.c.app.state.flow, "_stop_spec_rounds", not_yet)
    for _ in range(3):
        rejected(f, "R-1")
    steps(f, 2)
    assert planners(f) == 3 and rows(f, "autopilot try failed") == [] and gave_up(f) == []


def test_asking_again_inside_a_persons_request_is_not_the_persons_start(build):
    f = build
    planned_project(f)
    says(f)
    rejected(f, "R-1")

    async def step():
        with stops.by_person():
            await autopilot.advance(f.c.app.state.flow, "demo")
    f.c.portal.call(step)
    over(f)
    assert planners(f) == 3 and f.sql("SELECT 1 FROM audit_event WHERE action = 'started planning'") == []


def test_two_specs_sent_back_twice_each_are_not_the_limit(build):
    f = build
    planned_project(f)
    for item in ("R-1", "R-2", "R-1", "R-2"):  # three writings of the plan hold a rejected spec
        rejected(f, item)
    assert rounds(f) == 2 and gave_up(f) == []
    assert card(f)["title"] != "moshpit stopped trying"


def test_at_the_limit_the_card_names_the_spec_and_the_start_carries_the_leads_note(build):
    f = build
    planned_project(f)
    for _ in range(3):
        rejected(f, "R-1")
    f.until(lambda: gave_up(f), "gave up")
    rejected(f, "R-2")  # another spec, after the limit: the card stays with the one that hit it
    a = card(f)
    assert a["item"] == "R-1" and a["replan"] is True and a["primary"] is None
    assert all(x in a["detail"] for x in ("spec of R-1", "3 times", "Too wide", "Start planning"))
    prompts, write = [], f.script.on["planner"]

    async def planner(client, text, tools):
        prompts.append(text)
        await write(client, text, tools)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: prompts, "the planner of the person")
    over(f)
    assert all(x in prompts[0] for x in ("These specs were sent back", "R-1: Too wide", "R-2: Too wide"))


def test_an_approved_spec_does_not_count_as_sent_back(build, monkeypatch):
    """A person approves one approval after the lead rejected the newer one: the spec is approved."""
    f = build
    first = FOUR["milestones"][0]["items"][0]
    task = first["tasks"][0]
    monkeypatch.setitem(first, "spec", first["spec"] + "\n2. Part 1 is tested.")
    monkeypatch.setitem(first, "tasks", [{**task, "covers": "1"},
                                         {**task, "title": "Test part 1", "owns": ["t1.py"], "covers": "2"}])
    planned_project(f, gates=5)
    older, newer = [r["id"] for r in f.sql("SELECT id FROM approval WHERE gate = 'spec' AND"
                                          " json_extract(payload, '$.item_id') = 'R-1' ORDER BY rowid")]
    writer(f, words_only=("R-1",))
    lead_decides(f, newer, "reject")
    f.ok(f.decide(older, "approve"))
    f.c.portal.call(asyncio.sleep, 0.3)
    over(f)
    with f.c.app.state.flow.conn() as c:
        assert approvals.specs_sent_back(c, "demo") == []


def spec_of(item, n, writing):
    """A spec with n tasks, one criterion for each; every writing has other words."""
    lines = "\n".join(f"{k}. {item} part {k} works." for k in range(1, n + 1))
    return {"id": item, "title": f"Part {item}", "spec": f"Context: a toy.\n\n{lines}\n\nWriting {writing}.",
            "tasks": [{"title": f"Build {item} part {k}", "owns": [f"{item.lower()}_{k}.py"], "description": "Write it.",
                       "role": "backend-dev", "covers": str(k)} for k in range(1, n + 1)]}


def written_with(f, tasks):
    """A planner that writes every spec anew in each run. `tasks`: spec -> its number of tasks in each writing."""
    writings = []

    async def planner(client, text, tools):
        writings.append(text)
        n = len(writings)
        await tools.plan_write({"milestones": [{"id": "M1", "name": "Core", "items": [
            spec_of(item, per[min(n, len(per)) - 1], n) for item, per in tasks.items()]}]})
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")
    f.script.on["planner"] = planner
    advance(f)
    f.until(lambda: len(f.approvals("spec")) == sum(per[0] for per in tasks.values()), "spec gates")
    over(f)


def lead_pass(f, approve=()):
    """The lead decides all that is open, in order; `approve`: the places in that order it approves."""
    ids = [r["id"] for r in f.sql("SELECT id FROM approval WHERE gate = 'spec' AND status = 'open' ORDER BY rowid")]
    for n, aid in enumerate(ids):
        lead_decides(f, aid, "approve" if n in approve else "reject")
    f.c.portal.call(asyncio.sleep, 0.5)
    over(f)
    return len(ids)


@pytest.mark.parametrize("tasks", [{"R-1": [1]}, {"R-1": [2]}, {"R-1": [3]}, {"R-1": [2], "R-2": [3]},
                                   {"R-1": [1, 2]}, {"R-1": [2, 3]}, {"R-1": [3, 2]}],
                         ids=["1 task", "2 tasks", "3 tasks", "two specs", "1 task, then 2", "2 tasks, then 3", "3 tasks, then 2"])
def test_one_pass_of_the_lead_over_a_spec_counts_once(build, tasks):
    f = build
    written_with(f, tasks)
    for n in (1, 2):
        assert lead_pass(f) and rounds(f) == n and gave_up(f) == []
    lead_pass(f)
    f.until(lambda: gave_up(f), "gave up")
    assert rounds(f) == 3 and len(gave_up(f)) == 1 and card(f)["title"] == "moshpit stopped trying"


@pytest.mark.parametrize("approve", [(0, 1), (1, 2), (0, 2)], ids=["rejects the last", "rejects the first", "rejects the middle"])
def test_one_of_three_tasks_rejected_counts_and_the_approved_ones_do_not_clear_it(build, approve):
    f = build
    written_with(f, {"R-1": [3]})
    assert lead_pass(f, approve=approve) == 3 and rounds(f) == 1
    for n in (2, 3):
        assert lead_pass(f) and rounds(f) == n
    f.until(lambda: gave_up(f), "gave up")
    assert len(gave_up(f)) == 1


def test_an_approved_spec_starts_at_zero_and_the_other_keeps_its_count(build):
    f = build
    planned_project(f)
    for item in ("R-1", "R-1", "R-2"):
        rejected(f, item)
    assert rounds(f) == 2
    lead_decides(f, gate(f, "R-1"), "approve")
    assert rounds(f) == 1
