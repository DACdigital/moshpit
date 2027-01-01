"""A milestone round that changes screens: design is open in Build for that round only."""

import pytest

from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.flow import rounds
from tests.test_flow import build_flow  # noqa: F401
from tests.test_plan_kept_now import milestone
from tests.test_rounds import round_, started  # noqa: F401
from tests.test_rounds_plan import plan_write, sign, signing  # noqa: F401
from tests.test_rounds_sign import status
from tests.waiting import until

PAGE = "<!doctype html><html><body><h1>{}</h1></body></html>"


@pytest.fixture
def designing(signing):  # noqa: F811
    """A signed round that changes screens, with a designer that only records what it is told."""
    f = signing
    f.designer = []
    f.design_tools = []

    async def designer(client, text, tools):
        f.designer.append(text)
        f.design_tools.append(tools)

    f.script.on["designer"] = designer
    sign(f, screens_change=True)
    until(lambda: status(f) == "design" and design(f)["open"], "design open")
    return f


def design(f):
    return f.ok(f.get("/design"))


def versions(f):
    return {v["version"]: v for v in design(f)["versions"]}


def page(f, version):
    return (f.repo / f".moshpit/design/v{version}/home.html").read_text()


def start_designer(f):
    f.ok(f.post("/design/start"), 201)
    until(lambda: f.design_tools, "designer told")
    return f.design_tools[-1]


def write(f, tools, text, screen="home"):
    return f.c.portal.call(lambda: tools.design_write(screen, PAGE.format(text), None))


def approval(f, **body):
    return f.ok(f.post("/design/approve", body), 201)["approval"]


def code(r):
    return r.json()["error"]["code"]


def test_the_round_gets_its_own_version_as_a_copy_of_the_accepted_one(designing):
    f = designing
    got = versions(f)
    assert sorted(got) == [1, 2]
    assert got[1]["accepted"] and not got[2]["accepted"]
    assert page(f, 2) == page(f, 1)
    assert design(f)["round"] == {"name": "Export", "copy_of": 1} and not design(f)["start_refused"]
    [old], [new] = got[1]["screens"], got[2]["screens"]
    for key in ("png_url", "phone_png_url"):  # the copy shows the same pictures
        a, b = (f.c.get(s[key]) for s in (old, new))
        assert (b.status_code, b.content) == (200, a.content)
    assert f.phase() == {"discovery": "done", "design": "done", "build": "active"}


def test_the_version_is_made_once(designing):
    f = designing
    for _ in range(2):
        f.c.portal.call(f.service.go_on_rounds)
    assert sorted(versions(f)) == [1, 2]


def test_the_designer_changes_the_screens_and_the_approval_moves_the_round_on(designing):
    f = designing
    tools = start_designer(f)
    assert f.mid in f.designer[0] and "A CSV download." in f.designer[0]
    assert design(f)["start_refused"]
    write(f, tools, "Export")
    assert "Export" in page(f, 2) and "Export" not in page(f, 1)
    assert design(f)["round"] == {"name": "Export", "copy_of": None}
    a = approval(f)
    assert a["title"] == "Approve design v2"
    assert f.phase()["design"] == "done"  # the project's phase does not move
    f.ok(f.decide(a["id"]))
    until(lambda: f.planner, "planner told")
    assert status(f) == "plan"
    assert versions(f)[2]["accepted"] and not versions(f)[1]["accepted"]
    assert (f.repo / ".moshpit/design/accepted").read_text().strip() == "2"
    assert f.get("").json()["current_phase"] == "build"
    assert not design(f)["open"]
    with pytest.raises(GateError) as e:
        write(f, tools, "late")
    assert e.value.code == "WRONG_PHASE"


def test_changes_asked_for_copy_the_version_at_hand(designing):
    f = designing
    write(f, start_designer(f), "Export")
    f.ok(f.post("/design/request-changes", {"note": "bigger"}), 201)
    assert "Export" in page(f, 3)
    assert design(f)["round"]["copy_of"] is None  # a later version is not "still a copy" of what was accepted


def test_a_rejected_design_leaves_the_round_in_design(designing):
    f = designing
    write(f, start_designer(f), "Export")
    a = approval(f)
    f.ok(f.decide(a["id"], "reject"))
    assert status(f) == "design" and design(f)["open"]
    assert f.phase()["design"] == "done"
    assert f.planner == []


def test_only_the_version_at_hand_can_be_approved(designing):
    f = designing
    r = f.post("/design/approve", {"version": 1})
    assert (r.status_code, code(r)) == (409, "PHASE_NOT_ACTIVE")


def test_a_caller_cannot_mark_another_gate_as_the_rounds_design(designing):
    f = designing
    with f.service.conn() as c:  # a reopened Discovery can raise its gate while the round is in design
        c.execute("UPDATE phase SET status = 'reopened' WHERE id = 'discovery'")
        c.execute("UPDATE project SET current_phase = 'discovery'")
        c.commit()
        got = approvals.raise_gate(c, f.service.bus, "demo", "phase", "Sign again",
                                   payload={"phase_id": "discovery", "version": 1, "milestone_design": 1})
    assert "milestone_design" not in got.approval["payload"]
    assert f.phase()["discovery"] == "at_gate"
    assert status(f) == "design"


def test_a_reversed_approval_puts_the_round_back_to_design(designing):
    f = designing
    autonomous(f)
    write(f, start_designer(f), "Export")
    with f.service.conn() as c:  # no planner: the round stays before the plan
        c.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'planner'")
        c.commit()
    until(lambda: f.approvals("phase"), "design gate")
    [a] = f.approvals("phase")
    f.c.portal.call(lambda: f.c.app.state.gate_client.decide(a["id"], "approve", "ok", "A-01", project_id="demo"))
    until(lambda: status(f) == "plan", "approved")
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "not this"}))
    assert status(f) == "design" and design(f)["open"]


def lead_approves(f, aid):
    f.c.portal.call(lambda: f.c.app.state.gate_client.decide(aid, "approve", "ok", "A-01", project_id="demo"))


def planned_and_reversed(f):
    """The lead approved the design, the planner was told, and a person reversed the approval."""
    autonomous(f)
    write(f, start_designer(f), "Export")
    until(lambda: f.approvals("phase"), "design gate")
    [a] = f.approvals("phase")
    lead_approves(f, a["id"])
    until(lambda: f.planner, "planner told")
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "not this"}))


def test_after_a_reversal_a_new_approval_starts_the_planner_again(designing):
    f = designing
    planned_and_reversed(f)
    b = approval(f)
    lead_approves(f, b["id"])
    until(lambda: len(f.planner) == 2, "planner again")
    assert status(f) == "plan"


def test_the_stopped_planner_keeps_to_its_milestone_while_the_design_is_open_again(designing):
    f = designing
    planned_and_reversed(f)
    run = f.sql("SELECT planner_run FROM milestone_round")[0]["planner_run"]
    with f.service.conn() as c:
        assert rounds.planner_scope(c, "demo", run)["id"] == f.mid


def test_a_reversal_after_the_plan_was_written_leaves_the_round_closed(designing):
    f = designing
    autonomous(f)
    write(f, start_designer(f), "Export")
    until(lambda: f.approvals("phase"), "design gate")
    [a] = f.approvals("phase")
    lead_approves(f, a["id"])
    until(lambda: f.tools, "planner told")
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "not this"}))
    assert status(f) == "closed"


def test_an_approval_of_a_round_that_left_its_design_step_accepts_nothing(designing):
    f = designing
    write(f, start_designer(f), "Export")
    a = approval(f)
    with f.service.conn() as c:
        c.execute("UPDATE milestone_round SET status = 'dropped'")
        c.commit()
    f.ok(f.decide(a["id"]))
    assert status(f) == "dropped"
    assert not versions(f)[2]["accepted"]


def test_a_second_approve_is_refused_while_the_card_is_open(designing):
    f = designing
    write(f, start_designer(f), "Export")
    approval(f)
    r = f.post("/design/approve")
    assert (r.status_code, code(r)) == (409, "PHASE_NOT_ACTIVE")
    assert len(f.approvals("phase")) == 1


def test_design_is_open_only_while_the_project_is_in_build(designing):
    f = designing
    with f.service.conn() as c:  # a person reopened Discovery
        c.execute("UPDATE project SET current_phase = 'discovery'")
        c.commit()
    assert not design(f)["open"]
    assert code(f.post("/design/start")) == "WRONG_PHASE"


def test_the_home_card_points_to_the_design_that_waits(designing):
    f = designing
    with f.service.conn() as c:  # no other work, so that the card is about the round
        c.execute("UPDATE task SET status = 'done'")
        c.commit()
    act = f.ok(f.get("/next"))["action"]
    assert (act["title"], act["screen"]) == (f"Design the screens of {f.mid}", "design")


def autonomous(f):
    with f.service.conn() as c:
        set_autonomy(c, f.service.bus, "demo", "autonomous", actor_id="alex")


def test_the_autonomous_flow_starts_the_designer_of_a_round(signing):  # noqa: F811
    f = signing
    autonomous(f)
    told = []

    async def designer(client, text, tools):
        told.append(text)
        await tools.design_write("home", PAGE.format("Export"), None)

    f.script.on["designer"] = designer
    sign(f, screens_change=True)
    until(lambda: told and f.approvals("phase"), "designed and at the gate")
    assert f.approvals("phase")[0]["title"] == "Approve design v2"


def test_the_round_copies_the_accepted_version_not_a_later_refused_one(signing):  # noqa: F811
    f = signing
    f.service._next_version("demo")
    (f.repo / ".moshpit/design/v2/home.html").write_text("refused")
    sign(f, screens_change=True)
    until(lambda: 3 in versions(f), "v3")
    assert page(f, 3) == page(f, 1)


@pytest.mark.parametrize("path, body", [("start", None), ("request-changes", {"note": "x"}), ("approve", None)])
def test_design_outside_a_round_is_refused(signing, path, body):  # noqa: F811
    f = signing
    r = f.post(f"/design/{path}", body)
    assert (r.status_code, code(r)) == (409, "WRONG_PHASE")
    assert not design(f)["open"] and design(f)["round"] is None


def test_design_is_not_open_before_the_round_is_signed(signing):  # noqa: F811
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    r = f.post("/design/start")
    assert code(r) == "WRONG_PHASE"
