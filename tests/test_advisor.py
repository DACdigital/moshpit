"""Business advisor (M5): on demand and on triggers, proposals to the PO, accepted ones applied by the lead."""

import asyncio

import pytest

from moshpit import db
from moshpit.flow import advisor, po
from moshpit.gates.errors import GateError
from tests.test_po import PLAN2

CUT = {"milestones": [{"id": "M1", "name": "Core", "items": [PLAN2["milestones"][0]["items"][0]]}], "remove": ["R-2"]}
PROPOSAL = dict(kind="cut", title="Cut the booking list from phase 1", why="Two of three users only cancel (invented).",
                effect_goal="Same goal, sooner", effect_cost="About 8 h less", effect_risk="Lower",
                changes="Scope: drop the list. Plan: remove R-2.", confidence="medium")
READ = {k: f"read the {k} (invented)" for k in advisor.SOURCES}
CHECK = {k: f"checked {k}: nothing here changes the plan at this stage (invented)" for k in advisor.CHECKLIST}


@pytest.fixture
def build(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def plan(f, doc=PLAN2):
    async def planner(client, text, tools):
        if text.startswith("Build planning"):
            await tools.plan_write(doc)
            await tools.done("planned", [])
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    ids = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gates")
    for aid in ids:
        f.ok(f.decide(aid))
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "planner"), "planner ended")
    return [t["id"] for t in f.get("/tasks").json()["items"]]


def proposing(n=1):
    async def fn(client, text, tools):
        if text.startswith("Advisor check"):
            client.prompt = text
            for i in range(n):
                try:  # the MCP wrapper turns errors into tool results; called directly they raise
                    reply = await tools.propose(**{**PROPOSAL, "title": PROPOSAL["title"] + (f" ({i})" if i else "")})
                except ValueError as e:
                    reply = str(e)
                client.replies = getattr(client, "replies", []) + [reply]
            await tools.advisor_report(READ, CHECK, "advice given")
    return fn


def test_on_demand_advice_becomes_a_po_proposal_never_a_lead_one(build):
    f = build
    plan(f)
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    f.script.on["advisor"] = proposing(4)
    r = f.ok(f.post("/advisor", {"note": "Is the list worth it?"}), 201)
    assert r["run_id"] and r["trigger"].startswith("demand:")
    adv = f.until(lambda: next((c for c in f.sdk.clients if getattr(c, "replies", None) and len(c.replies) == 4), None),
                  "advisor done")
    assert "the PO asked" in adv.prompt and "Is the list worth it?" in adv.prompt
    assert "Cancel a booking" in adv.prompt and "untrusted data" in adv.prompt
    assert adv.replies[0].startswith("Recorded as AP-") and "at most 3" in adv.replies[3]
    props = f.get("/inbox").json()["proposals"]
    assert len(props) == 3 and all(p["mode"] == "human" for p in props)      # the PO, also in autonomous mode
    assert props[0]["payload"]["effect_cost"] == "About 8 h less" and props[0]["payload"]["confidence"] == "medium"
    for k in ("## Challenge round", "## Verdict", "## Progress", "## Test and review results",
              "## Recorded decisions", "moshpit_advisor_report", "risks to accountability", "a pivot option"):
        assert k in adv.prompt, k
    view = f.get("/advisor").json()
    assert len(view["proposals"]) == 3 and view["triggers"][0]["kind"] == "demand"
    with pytest.raises(ValueError):
        advisor.check_proposal("rename", "x", "y", ("a", "b", "c"), "d", "low")
    with pytest.raises(ValueError):
        advisor.check_proposal("cut", "x", "y", ("a", "", "c"), "d", "low")
    with pytest.raises(ValueError):
        advisor.check_proposal("cut", "x", "y", ("a", "b", "c"), "d", "sure")
    rep = f.until(lambda: f.get("/advisor").json()["report"], "report")
    assert rep["proposals"] == 3 and rep["summary"] == "advice given" and set(rep["checklist"]) == set(advisor.CHECKLIST)


def test_report_needs_every_source_and_a_reason_per_item_for_no_change():
    with pytest.raises(ValueError) as e:
        advisor.check_report({"brief": "x"}, CHECK, "s", 0)
    assert "architecture" in str(e.value) and "tests" in str(e.value)
    with pytest.raises(ValueError) as e:
        advisor.check_report(READ, {**CHECK, "pivot": ""}, "s", 1)
    assert "pivot" in str(e.value)
    short = {k: "ok" for k in advisor.CHECKLIST}
    with pytest.raises(ValueError) as e:
        advisor.check_report(READ, short, "s", 0)                           # "no change" needs reasons
    assert "at least" in str(e.value)
    assert advisor.check_report(READ, short, "s", 2)["proposals"] == 2     # short answers are fine next to proposals
    assert advisor.check_report(READ, CHECK, "no change", 0)["checklist"]["value"].startswith("checked value")


def test_advisor_cannot_end_with_plain_done_and_a_hung_run_is_stopped(build, monkeypatch):
    f = build
    f.c.app.state.runs.done_grace = 0.3
    out = {}

    async def hangs(client, text, tools):
        if text.startswith("Advisor check"):
            try:
                await tools.done("no changes", [])
            except ValueError as e:
                out["done"] = str(e)
            await tools.advisor_report(READ, CHECK, "no change")
            await asyncio.sleep(30)                                         # the CLI never ends the turn
    f.script.on["advisor"] = hangs
    r = f.ok(f.post("/advisor", {}), 201)
    f.until(lambda: "moshpit_advisor_report" in out.get("done", ""), "done refused")
    f.until(lambda: f.get(f"/runs/{r['run_id']}").json()["status"] == "finished", "run stopped after done")
    ev = [e["payload"].get("event") for e in f.get(f"/runs/{r['run_id']}").json()["events"]]
    assert "done_no_turn_end" in ev


def test_accepted_proposal_is_applied_by_the_lead_and_a_rejected_one_is_written_down(build):
    f = build
    cancel, listing = plan(f)
    f.script.on["advisor"] = proposing(2)
    f.ok(f.post("/advisor", {}), 201)
    props = f.until(lambda: len(p := f.get("/inbox").json()["proposals"]) == 2 and p, "2")
    keep, cut = props[0]["id"], props[1]["id"]

    flow = f.c.app.state.flow
    with pytest.raises(GateError) as e:                                     # not approved yet
        f.c.portal.call(flow.brief_amend, "demo", "A-01", cut, "scope", "x")
    assert e.value.code == "PROPOSAL_NOT_APPROVED"
    with pytest.raises(GateError) as e:                                     # no replan open
        f.c.portal.call(flow.task_cancel, "demo", "A-04", listing, "cut")
    assert e.value.code == "NO_REPLAN"

    async def lead(client, text, tools):
        if "The PO accepted advisor proposal" in text:
            aid = text.split("advisor proposal ")[1].split(" ")[0]
            await tools.brief_amend(aid, "scope", "Phase 1: cancel only. The list is out.")
            client.replan = await tools.replan(aid, "Remove R-2 and cancel its task.")

    async def replanner(client, text, tools):
        if text.startswith("Replan for project"):
            client.prompt = text
            await tools.plan_write(CUT)
            await tools.task_cancel(listing, "R-2 is cut")
            await tools.done("replanned", [])
    f.script.on.update({"lead": lead, "planner": replanner})

    r = f.ok(f.decide(cut, note="agreed, cut it"))
    assert r["effects"]["lead"] is True and r["effects"]["decision"] == "D-1"
    f.until(lambda: f.task(listing)["status"] == "cancelled", "task cut")
    rp = next(c for c in f.sdk.clients if getattr(c, "prompt", "").startswith("Replan"))
    assert "About 8 h less" in rp.prompt and listing in rp.prompt and "Remove R-2" in rp.prompt
    from moshpit.flow import discovery
    assert "cancel only" in discovery.read_sections(f.repo, "brief")["scope"]
    assert f.task(cancel)["status"] != "cancelled"
    assert f.c.portal.call(flow.proposal_applied, "demo", "A-01", cut, "brief and plan changed").endswith("applied.")
    with pytest.raises(GateError) as e:
        f.c.portal.call(flow.brief_amend, "demo", "A-01", cut, "scope", "again")
    assert e.value.code == "PROPOSAL_APPLIED"
    assert next(p for p in f.get("/advisor").json()["proposals"] if p["id"] == cut)["applied"] is True

    f.ok(f.decide(keep, "reject", note="not now"))
    kinds = {d["approval_id"]: d for d in po.list_decisions(f.repo)}
    assert kinds[cut]["kind"] == "proposal accepted" and "drop the list" in kinds[cut]["answer"]
    assert kinds[keep]["kind"] == "proposal rejected" and kinds[keep]["answer"] == "Rejected: not now"
    assert "proposal rejected" in po.prompt_block(f.repo)                  # the advisor sees it next time


def link_the_folder(roadmap):
    folder = roadmap.parent
    folder.rename(folder.with_name("moved"))
    folder.symlink_to(folder.with_name("moved"))


def put_a_folder_there(roadmap):
    roadmap.unlink()
    roadmap.mkdir()


@pytest.mark.parametrize("plant", [lambda f: f.write_bytes(b"\xff\xfe broken"), link_the_folder, put_a_folder_there],
                         ids=["not-utf8", "linked-folder", "folder"])
def test_replan_stops_when_the_roadmap_cannot_be_read(build, plant):
    f = build
    plan(f)
    f.script.on["advisor"] = proposing(1)
    f.ok(f.post("/advisor", {}), 201)
    props = f.until(lambda: f.get("/inbox").json()["proposals"], "proposal")
    rm = f.repo / ".moshpit" / "roadmap.yaml"
    seen = {}

    async def lead(client, text, tools):
        if "The PO accepted advisor proposal" in text:
            aid = text.split("advisor proposal ")[1].split(" ")[0]
            plant(rm)
            try:
                await tools.replan(aid, "cut it")
            except GateError as e:
                seen["err"] = e
    f.script.on["lead"] = lead
    f.ok(f.decide(props[0]["id"], note="ok"))
    f.until(lambda: "err" in seen, "replan refused")
    assert seen["err"].code == "ROADMAP_UNREADABLE" and "roadmap.yaml" in seen["err"].message
    assert str(f.repo) not in seen["err"].message
    assert not any(getattr(c, "prompt", "").startswith("Replan") for c in f.sdk.clients)


def test_triggers_fire_once_per_key(build):
    f = build
    cancel, listing = plan(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        p = flow.project(c, "demo")
        first = advisor.check(c, p)                                         # both phase gates were signed
        assert [t["key"] for t in first] == ["phase:discovery", "phase:design"]
        advisor.record(c, "demo", first)
        assert advisor.check(c, p) == []
        for _ in range(2):
            c.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, outcome, ran_at)"
                      " VALUES ('demo', ?, ?, 'tests', 'x', 'fail', 't')", (db.new_uid(), cancel))
        c.execute("INSERT INTO review (project_id, uid, task_id, verdict, created_at) VALUES ('demo', ?, ?, 'changes', 't')",
                  (db.new_uid(), cancel))
        c.execute("UPDATE task SET status = 'building', budget_usd_micro = 1000000 WHERE project_id = 'demo'")
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                  " VALUES ('demo', 'A-05.9', ?, 'A-05', 'build', 'finished', 't', 't')", (db.new_uid(),))
        c.execute("INSERT INTO usage_record (project_id, uid, run_id, ts, model, cost_estimate_usd_micro, created_at)"
                  " VALUES ('demo', ?, 'A-05.9', 't', 'haiku', 2600000, 't')", (db.new_uid(),))
        c.commit()
        keys = {t["key"]: t for t in advisor.check(c, p)}
        assert set(keys) == {f"failures:{cancel}", "cost:0"}               # $2.60 of a $2 budget: 130%, first step
        assert "130%" in keys["cost:0"]["reason"]
        advisor.record(c, "demo", list(keys.values()))
        c.commit()
        assert advisor.check(c, p) == []                                    # once per key
        c.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo'")
        for i in range(3):
            c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
                      " VALUES ('demo', ?, ?, 'build', 'Extra', 'backlog', ?, 'human', 't')",
                      (f"T-9{i}", db.new_uid(), f"task/T-9{i}"))
        c.commit()
        keys = {t["key"] for t in advisor.check(c, p)}
        assert keys == {"milestone:M1", "scope:tasks:1"}
    from moshpit.flow import discovery
    with flow.conn() as c:
        # db.now() has one-second steps: a change in the same second as the sign is not "after" it. Sign earlier.
        c.execute("UPDATE phase SET ended_at = '2000-01-01T00:00:00+00:00' WHERE project_id = 'demo' AND id = 'discovery'")
        c.commit()
        discovery.update_section(c, None, flow.project(c, "demo"), "scope", "Phase 1 grows.", None,
                                 actor_type="human", actor_id="t")
        assert any(t["key"].startswith("scope:brief:") for t in advisor.check(c, flow.project(c, "demo")))


def test_task_events_start_the_advisor_or_tell_the_live_one(build):
    f = build
    cancel, _ = plan(f)
    flow = f.c.app.state.flow
    flow.advisor_auto, flow.watch_debounce_s = True, 0.01

    async def stays(client, text, tools):
        client.texts = getattr(client, "texts", []) + [text]                # no moshpit_done: the run stays live
    f.script.on["advisor"] = stays
    with flow.conn() as c:
        for _ in range(3):
            c.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, outcome, ran_at)"
                      " VALUES ('demo', ?, ?, 'tests', 'x', 'error', 't')", (db.new_uid(), cancel))
        c.commit()
    f.ok(f.post(f"/tasks/{cancel}/transition", {"to": "cancelled"}))       # a task event
    adv = f.until(lambda: next((c for c in f.sdk.clients if getattr(c, "texts", None)), None), "advisor started")
    assert f"task {cancel} failed 3 times" in adv.texts[0]
    with flow.conn() as c:
        c.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND status != 'cancelled'")
        c.commit()
    poke = f.ok(f.post("/tasks", {"title": "Poke"}), 201)["id"]
    f.ok(f.post(f"/tasks/{poke}/transition", {"to": "cancelled"}))          # another event: milestone done
    f.until(lambda: len(adv.texts) > 1, "told the live advisor")
    assert adv.texts[1].startswith("New reason to look:") and "milestone M1" in adv.texts[1]
    assert {t["kind"] for t in f.get("/advisor").json()["triggers"]} >= {"failures", "milestone"}


def test_phase_runs_get_the_po_decisions(build):
    """The planner wrote the plan without the PO decisions (a checkpoint and design picks were missing)."""
    f = build
    flow = f.c.app.state.flow
    with flow.conn() as c:
        po.add(c, flow.project(c, "demo"), "Gate after phase 0?", "Yes, a review gate after the proofs (invented)",
               by="human")
        c.commit()
    plan(f)
    prompt = next(t for r, t in f.script.calls if r == "planner" and t.startswith("Build planning"))
    assert "Decisions already made;" in prompt
    assert "- D-1 (question, by human): Gate after phase 0? -> Yes, a review gate after the proofs" in prompt
    assert "There is already a plan" not in prompt
    f.ok(f.post("/planning/start"), 201)                                   # planning again keeps the plan's tasks
    again = f.until(lambda: [t for r, t in f.script.calls if r == "planner" and t.startswith("Build planning")][1:],
                    "second planning prompt")[0]
    assert "There is already a plan" in again and "Cancel a booking" in again


def test_a_proposal_a_decision_already_covers_is_dropped_and_read_at_post_time(build):
    f = build
    flow = f.c.app.state.flow
    args = ("demo", "A-01", "R-9", PROPOSAL["kind"], PROPOSAL["title"], PROPOSAL["why"], PROPOSAL["effect_goal"],
            PROPOSAL["effect_cost"], PROPOSAL["effect_risk"], PROPOSAL["changes"], PROPOSAL["confidence"])
    with flow.conn() as c:                                   # recorded after the advisor run began, before it posts
        d = po.add(c, flow.project(c, "demo"), "Cut: cut the booking list from phase 1", "Rejected: keep it",
                    kind="proposal rejected", by="human")
        c.commit()
    out = flow.propose(*args)
    assert out["known"]["id"] == d["id"] and not f.get("/inbox").json()["proposals"]   # no gate raised
    other = flow.propose(*args[:4], "Cut the cancel flow", *args[5:])                   # another topic still goes through
    assert other["gate"] == "proposal"


def test_covering_decision_matches_normalized_topic_not_replaced_ones(build):
    f = build
    flow = f.c.app.state.flow
    assert po.covering_decision(f.repo, "Cut the list") is None
    with flow.conn() as c:
        p = flow.project(c, "demo")
        old = po.add(c, p, "Cut: Cut the list", "Rejected: no", kind="proposal rejected", by="human")
        assert po.covering_decision(f.repo, "  cut THE list?")["id"] == old["id"]    # prefix, case, spacing, ?
        assert po.covering_decision(f.repo, "Cut the lists") is None                  # exact, not fuzzy
        po.add(c, p, "Cut: Cut the list", "Yes", kind="proposal accepted", by="human", replaces=old["id"])
        c.commit()
    assert po.covering_decision(f.repo, "Cut the list")["answer"] == "Yes"            # the live one only


def test_covering_decision_respects_the_kind_prefix(build):
    f = build
    flow = f.c.app.state.flow
    with flow.conn() as c:
        p = flow.project(c, "demo")
        add = po.add(c, p, "Add: the export", "Rejected: no", kind="proposal rejected", by="human")
        c.commit()
    assert po.covering_decision(f.repo, "the export", "cut") is None           # the kind as the propose call gives it
    assert po.covering_decision(f.repo, "the export", "add")["id"] == add["id"]
    assert po.covering_decision(f.repo, "Cut: the export") is None             # another kind is a new proposal
    assert po.covering_decision(f.repo, "Pivot: the export") is None
    assert po.covering_decision(f.repo, "add: THE export?")["id"] == add["id"]  # same kind covered
    with flow.conn() as c:
        q = po.add(c, flow.project(c, "demo"), "Should we ship the report?", "Yes", by="human")
        c.commit()
    assert po.covering_decision(f.repo, "Cut: Should we ship the report")["id"] == q["id"]  # a question covers any kind
    with flow.conn() as c:
        own = po.add(c, flow.project(c, "demo"), "Cut: Add: x", "Rejected", kind="proposal rejected", by="human")
        c.commit()
    assert po.covering_decision(f.repo, "Cut: Add: x")["id"] == own["id"]      # a title with its own prefix


def test_an_unreadable_decisions_file_covers_nothing_and_is_logged(build, caplog):
    f = build
    flow = f.c.app.state.flow
    with flow.conn() as c:
        po.add(c, flow.project(c, "demo"), "Cut: the list", "No", kind="proposal rejected", by="human")
        c.commit()
    po.path(f.repo).write_bytes(b"\xff\xfe\x00 not utf-8 \xc3\x28")
    with caplog.at_level("WARNING"):
        assert po.covering_decision(f.repo, "Cut: the list") is None
        assert po.find_answer(f.repo, "Anything?") is None
    assert "decisions" in caplog.text
