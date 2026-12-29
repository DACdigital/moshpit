"""A signed milestone round: the planner plans that milestone only, and what a stopped run or server leaves undone."""

import pytest

from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401
from tests.test_rounds import refused, round_, rounds, started, write  # noqa: F401
from tests.test_rounds_sign import card, status
from tests.test_plan_kept_now import milestone
from tests.waiting import until


@pytest.fixture
def signing(round_):  # noqa: F811
    f = round_
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")  # the first planner's open run
    f.planner = []  # what each planner run was told
    f.tools = []

    async def planner(client, text, tools):
        f.planner.append(text)
        f.tools.append(tools)

    f.script.on["planner"] = planner
    return f


def sign(f, **over):
    a = card(f, **over)
    f.ok(f.decide(a["id"]))


def planning(f, **over):
    sign(f, **over)
    until(lambda: f.planner, "planner told")
    return f.tools[-1]


def milestones(f):
    return {r["id"] for r in f.sql("SELECT id FROM milestone")}


def plan_write(f, tools, *more):
    return f.c.portal.call(lambda: tools.plan_write({"milestones": [*more]}))


def stop(f, role):
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", role)


def card_title(f):
    return f.ok(f.c.get(f.p + "/next"))["action"]["title"]


def test_the_signature_starts_a_planner_for_the_milestone(signing):
    f = signing
    planning(f)
    told = f.planner[0]
    for part in ("one milestone", f.mid, '"Export"', "A person takes their data out.", "A CSV download.",
                 "Phase 2: CSV export."):
        assert part in told, part
    assert status(f) == "plan"


def test_the_plan_of_the_milestone_closes_the_round(signing):
    f = signing
    tools = planning(f)
    before = milestones(f)
    plan_write(f, tools, milestone(f.mid, name="Export"))
    assert status(f) == "closed"
    assert f.sql("SELECT milestone_id FROM roadmap_item WHERE id = 'R-9'")[0]["milestone_id"] == f.mid
    assert milestones(f) == before


@pytest.mark.parametrize("more", [
    [{"id": "M9", "name": "Other", "items": [{"id": "R-8", "title": "x", "spec": "1. x",
                                              "tasks": [{"title": "x", "owns": ["x.py"]}]}]}],
    [milestone("M1", name="Core")],
], ids=["a new milestone", "another milestone"])
def test_the_planner_writes_no_other_milestone(signing, more):
    f = signing
    tools = planning(f)
    refused(lambda: plan_write(f, tools, milestone(f.mid, name="Export", item="R-7"), *more), "OUT_OF_SCOPE")
    assert status(f) == "plan"


def test_a_plan_that_leaves_the_milestone_empty_does_not_close_the_round(signing):
    f = signing
    tools = planning(f)
    plan_write(f, tools)
    assert status(f) == "plan"


def test_screens_that_change_wait_for_the_design_and_no_planner_starts(signing):
    f = signing
    sign(f, screens_change=True)
    until(lambda: status(f) == "design", "signed")
    f.c.portal.call(f.service.go_on_rounds)
    assert f.planner == []


def test_a_stopped_planner_is_not_started_again_by_itself_but_a_person_can(signing):
    f = signing
    with f.service.conn() as c:  # no other work, so that the card is about the round
        c.execute("UPDATE task SET status = 'done'")
        c.commit()
    planning(f)
    assert card_title(f) == f"The crew is preparing {f.mid}"
    refused(lambda: f.c.portal.call(f.service.retry_round, "demo"), "NO_ROUND")  # it still runs
    stop(f, "planner")
    f.c.portal.call(f.service.go_on_rounds)
    assert len(f.planner) == 1
    assert card_title(f) != f"The crew is preparing {f.mid}"
    f.c.portal.call(f.service.retry_round, "demo")
    until(lambda: len(f.planner) == 2, "planner again")
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"


@pytest.mark.parametrize("role", ["analyst", "architect"])
def test_a_person_starts_a_stopped_writer_again(signing, role):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    if role == "architect":
        write(f, "analyst", delivers="CSV.", sections={}, screens_change=False, data_access=False)
        started(f, "architect")
    before = len(f.crew.told[role])
    stop(f, role)
    f.c.portal.call(f.service.retry_round, "demo")
    until(lambda: len(f.crew.told[role]) == before + 1, "again")
    stop(f, role)


def test_a_dropped_round_leaves_the_milestone_kept(signing):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    f.c.portal.call(f.service.drop_round, "demo")
    assert status(f) == "dropped"
    f.ok(f.c.put(f"{f.p}/roadmap/future/{f.mid}", json={"name": "Export", "goal": "Another goal."}))


@pytest.mark.parametrize("at", ["sign", "plan"])
def test_a_round_is_not_dropped_at_or_after_the_signature(signing, at):
    f = signing
    if at == "sign":
        card(f)
    else:
        planning(f)
    with pytest.raises(GateError) as e:
        f.c.portal.call(f.service.drop_round, "demo")
    assert e.value.code == "NO_ROUND" and status(f) == at


def test_a_restart_applies_a_signature_that_was_not_applied_and_starts_the_planner(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:  # approved, and the server stopped before anything followed
        c.execute("UPDATE approval SET status = 'approved' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    until(lambda: f.planner, "planner told")
    assert status(f) == "plan"


def test_a_restart_sends_back_a_rejection_that_was_not_sent(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:
        c.execute("UPDATE approval SET status = 'rejected', decision_note = 'Too wide.' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    until(lambda: any("Too wide." in t for t in f.crew.told["analyst"]), "analyst told")
    assert status(f) == "questions"


def test_a_restart_frees_a_planner_start_that_was_cut_off(signing):
    f = signing
    planning(f)
    stop(f, "planner")
    with f.service.conn() as c:
        c.execute("UPDATE milestone_round SET planner_run = ''")
        c.commit()
    f.c.portal.call(f.service.start_queue_at_boot)
    until(lambda: len(f.planner) == 2, "planner again")
    assert rounds(f)[0]["planner_run"]
