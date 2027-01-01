"""The lead of an autonomous project starts the next kept milestone, with a person's go-ahead for it."""

import asyncio
import contextlib

import pytest

from moshpit import db, stops
from moshpit.flow import autopilot, plan
from moshpit.gates.errors import GateError
from moshpit.workers.mcp import LEAD_TOOLS, build_tools
from tests.test_flow import build_flow  # noqa: F401
from tests.test_plan_kept_now import milestone
from tests.test_rounds import EXPORT, round_, rounds, started  # noqa: F401
from tests.test_rounds_faults import login_expires
from tests.test_rounds_page import all_built
from tests.waiting import until

UI = {"sec-fetch-site": "same-origin"}
OTHER = {"name": "Numbers", "goal": "The team sees the numbers.", "features": ["Per month"]}
TOLD = "SELECT 1 FROM audit_event WHERE action = 'told lead of go-ahead'"


def sql(f, statement, *args):
    with f.service.conn() as c:
        c.execute(statement, args)
        c.commit()


def autonomous(f):
    sql(f, "UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")


def tick(f, mid=None, on=True, headers=UI):
    return f.c.put(f"{f.p}/roadmap/future/{mid or f.mid}/go-ahead", json={"on": on}, headers=headers)


def ticked(f, mid=None):
    phases = f.ok(f.get("/roadmap/view"))["phases"]
    return {p["id"] for p in phases if p.get("go_ahead")}


def lead_start(f, mid=None):
    return f.c.portal.call(f.service.lead_start_milestone, "demo", "A-lead", mid or f.mid)


def refused(f, code, mid=None):
    with pytest.raises(GateError) as e:
        lead_start(f, mid)
    assert e.value.code == code, e.value.message
    return e.value.message


@pytest.fixture
def ready(round_):  # noqa: F811
    f = round_
    all_built(f)
    autonomous(f)
    f.ok(tick(f))
    return f


def test_a_person_gives_the_go_ahead_and_takes_it_back(round_):  # noqa: F811
    f = round_
    autonomous(f)
    assert ticked(f) == set()
    f.ok(tick(f))
    assert ticked(f) == {f.mid}
    f.ok(tick(f, on=False))
    assert ticked(f) == set()
    said = f.sql("SELECT action, actor_type FROM audit_event WHERE action LIKE '%go-ahead%' ORDER BY id")
    assert [(r["action"], r["actor_type"]) for r in said] == [("gave go-ahead", "human"), ("took back go-ahead", "human")]


@pytest.mark.parametrize("headers", [{}, {"origin": "http://elsewhere.example"}, {"sec-fetch-site": "cross-site"}],
                         ids=["no browser", "another origin", "cross site"])
def test_only_the_moshpit_page_gives_it(round_, headers):  # noqa: F811
    f = round_
    autonomous(f)
    assert tick(f, headers=headers).json()["error"]["code"] == "FOREIGN_ORIGIN"
    assert ticked(f) == set()


def test_a_supervised_project_takes_no_go_ahead(round_):  # noqa: F811
    f = round_
    assert tick(f).json()["error"]["code"] == "NOT_AUTONOMOUS"
    f.ok(tick(f, on=False))


@pytest.mark.parametrize("mid, code", [("M1", "MILESTONE_STARTED"), ("M99", "NOT_FOUND")], ids=["planned", "unknown"])
def test_only_a_kept_milestone_takes_a_go_ahead(round_, mid, code):  # noqa: F811
    autonomous(round_)
    assert tick(round_, mid).json()["error"]["code"] == code


def test_the_lead_starts_the_round_and_the_go_ahead_is_used_up(ready):
    f = ready
    lead_start(f)
    started(f)
    [row] = rounds(f)
    assert (row["milestone_id"], row["status"]) == (f.mid, "questions")
    [said] = f.sql("SELECT actor_type, actor_id FROM audit_event WHERE action = 'started milestone round'")
    assert (said["actor_type"], said["actor_id"]) == ("agent", "A-lead")
    assert f.sql("SELECT go_ahead FROM milestone WHERE id = ?", f.mid)[0]["go_ahead"] is None


def test_the_lead_cannot_start_a_round_a_person_dropped(ready):
    f = ready
    lead_start(f)
    started(f)
    f.ok(f.post("/round/drop"))
    refused(f, "NO_GO_AHEAD")


def test_a_persons_own_start_uses_the_go_ahead_up_too(ready):
    f = ready
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    f.ok(f.post("/round/drop"))
    refused(f, "NO_GO_AHEAD")


def edit(f, **over):
    f.ok(f.c.put(f"{f.p}/roadmap/future/{f.mid}", json={**EXPORT, **over}))


@pytest.mark.parametrize("over", [{"goal": "Another goal."}, {"features": ["CSV file", "PDF file"]}],
                         ids=["goal", "features"])
def test_the_go_ahead_ends_when_goal_or_features_change(ready, over):
    f = ready
    edit(f, **over)
    assert ticked(f) == set()
    refused(f, "NO_GO_AHEAD")


@pytest.mark.parametrize("over", [{"goal": "Another goal."}, {"features": ["CSV file", "PDF file"]}],
                         ids=["goal", "features"])
def test_the_old_goal_or_features_written_back_do_not_revive_it(ready, over):
    f = ready
    edit(f, **over)
    edit(f)
    assert ticked(f) == set()
    refused(f, "NO_GO_AHEAD")


def test_a_new_name_keeps_it(ready):
    f = ready
    edit(f, name="Take it out")
    assert ticked(f) == {f.mid}


def _no_tick(f):
    f.ok(tick(f, on=False))


def _supervised(f):
    sql(f, "UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")


def _unfinished(f):
    sql(f, "UPDATE task SET status = 'building'")


def _design_phase(f):
    sql(f, "UPDATE project SET current_phase = 'design' WHERE id = 'demo'")


@pytest.mark.parametrize("change, code", [(_no_tick, "NO_GO_AHEAD"), (_supervised, "NOT_AUTONOMOUS"),
                                          (_unfinished, "WORK_OPEN"), (_design_phase, "WRONG_PHASE")],
                         ids=["no go-ahead", "supervised", "work open", "not in build"])
def test_the_lead_is_refused(ready, change, code):
    f = ready
    change(f)
    refused(f, code)
    assert rounds(f) == []


def test_the_lead_starts_only_the_next_one(ready):
    f = ready
    later = f.ok(f.post("/roadmap/future", OTHER), 201)["id"]
    f.ok(tick(f, later))
    assert f.mid in refused(f, "NOT_NEXT", later)
    assert rounds(f) == []


@pytest.mark.parametrize("mid", ["M1", "M99"], ids=["planned", "unknown"])
def test_the_lead_starts_only_a_kept_milestone(ready, mid):
    refused(ready, "NOT_NEXT", mid)


def test_one_round_at_a_time(ready):
    f = ready
    later = f.ok(f.post("/roadmap/future", OTHER), 201)["id"]
    f.ok(f.post(f"/roadmap/future/{later}/start"), 201)
    started(f)
    refused(f, "ROUND_OPEN")


def test_a_start_that_fails_gives_the_go_ahead_back(ready, monkeypatch):
    f = ready
    login_expires(f, monkeypatch)
    refused(f, "START_FAILED")
    assert rounds(f) == [] and ticked(f) == {f.mid}


def test_kill_holds_the_lead_and_the_go_ahead_stays(ready):
    f = ready
    f.c.portal.call(f.c.app.state.runs.kill_all)
    refused(f, "START_STOPPED")
    assert rounds(f) == [] and ticked(f) == {f.mid}


def test_a_plan_written_meanwhile_keeps_the_go_ahead(ready):
    f = ready
    with f.service.conn() as c:
        project = f.service.project(c, "demo")
        plan.write_plan(c, f.service.bus, project, {"milestones": [milestone("M9", name="More")]}, agent_id=None)
    assert ticked(f) == {f.mid}


def advance(f, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    f.c.portal.call(autopilot.advance, f.service, "demo")

    async def noticed():  # the notice to the lead is a background task of its own
        while waiting := [t for t in f.service.background if t.get_name() == "go-ahead notice demo"]:
            await asyncio.wait(waiting)

    f.c.portal.call(noticed)


def test_the_lead_is_told_once_when_the_work_is_done(round_, monkeypatch):  # noqa: F811
    f = round_
    told, tools = [], []

    async def lead(client, text, t):
        told.append(text)
        tools.append(t)

    f.script.on["lead"] = lead
    autonomous(f)
    f.ok(tick(f))
    advance(f, monkeypatch)
    assert not [t for t in told if "moshpit_start_milestone" in t]  # work is still open
    all_built(f)
    advance(f, monkeypatch)
    until(lambda: [t for t in told if "moshpit_start_milestone" in t], "lead told")
    advance(f, monkeypatch)
    said = f.sql("SELECT object_id FROM audit_event WHERE action = 'told lead of go-ahead'")
    assert [r["object_id"] for r in said] == [f.mid]
    f.c.portal.call(tools[-1].start_milestone, f.mid)  # the lead's own tool
    started(f)
    assert rounds(f)[0]["milestone_id"] == f.mid


def test_the_lead_is_not_told_outside_build(round_, monkeypatch):  # noqa: F811
    f = round_
    all_built(f)
    autonomous(f)
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    f.ok(tick(f))
    sql(f, "UPDATE project SET current_phase = 'design' WHERE id = 'demo'")
    advance(f, monkeypatch)
    assert f.sql(TOLD) == []


def test_two_steps_at_once_send_one_notice(round_, monkeypatch):  # noqa: F811
    f = round_
    all_built(f)
    autonomous(f)
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    f.ok(tick(f))
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)

    async def twice():
        for _ in range(2):  # the second step comes before the first one's notice has run
            await autopilot.advance(f.service, "demo")

    f.c.portal.call(twice)
    advance(f, monkeypatch)
    assert len(f.sql(TOLD)) == 1


def test_only_the_lead_has_the_tool(ready):
    f = ready
    assert "start_milestone" in LEAD_TOOLS
    names = [t.name for t in build_tools(object(), False, "builder")]
    assert "moshpit_start_milestone" not in names
    later = f.ok(f.post("/roadmap/future", OTHER), 201)["id"]
    f.ok(f.post(f"/roadmap/future/{later}/start"), 201)  # a person's round: its analyst is not the lead
    tools = started(f)
    with pytest.raises(Exception, match="only the lead"):
        f.c.portal.call(tools.start_milestone, f.mid)


def test_a_persons_request_around_the_lead_does_not_pass_kill(ready):
    f = ready
    f.c.portal.call(f.c.app.state.runs.kill_all)

    async def inside_a_persons_request():
        with stops.by_person():
            await f.service.lead_start_milestone("demo", "A-lead", f.mid)

    with pytest.raises(GateError) as e:
        f.c.portal.call(inside_a_persons_request)
    assert e.value.code == "START_STOPPED", e.value.message


def test_the_lead_is_not_told_while_a_round_is_open(round_, monkeypatch):  # noqa: F811
    f = round_
    all_built(f)
    autonomous(f)
    later = f.ok(f.post("/roadmap/future", OTHER), 201)["id"]
    f.ok(f.post(f"/roadmap/future/{later}/start"), 201)
    started(f)
    f.ok(tick(f))
    advance(f, monkeypatch)
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'told lead of go-ahead'") == []


def test_an_older_database_gets_the_column(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        c.execute("ALTER TABLE milestone DROP COLUMN go_ahead")
        c.execute("UPDATE schema_version SET version = 56")
        c.commit()
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        assert "go_ahead" in {r["name"] for r in c.execute("PRAGMA table_info(milestone)")}
