"""Discovery (spec M4 4.1, 4.2, 4.4): two agents, challenge round, lead verdict, checks, gate, feasibility, next action.

Real app, fake SDK client, scripted agents. No network.
"""

import asyncio
import copy
import threading

import pytest
import yaml

from moshpit.flow import discovery, roadmap_view
from moshpit.gates.errors import GateError
from tests.flow_env import (ARCH, BRIEF, ESTIMATE, MOCKUP, _analyst_script, _architect_script, _lead_script, make_api)
from tests.waiting import hold_open


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def scripted(f, analyst=_analyst_script, architect=_architect_script, lead=_lead_script):
    f.script.on.update({"analyst": analyst, "architect": architect, "lead": lead})


def stage(f):
    return f.get("/discovery").json()["stage"]


def live_roles(f):
    return sorted(v.role_id for v in f.c.app.state.runs.live.values())


# acceptance 2 -------------------------------------------------------------------------------

def test_one_message_runs_discovery_to_a_signed_gate(flow):
    f = flow
    scripted(f)
    r = f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    assert sorted(r["started"]) == ["analyst", "architect"] and set(r["run_ids"]) == {"analyst", "architect"}
    d = f.until(lambda: (x := f.get("/discovery").json())["stage"] == "ready" and x, "stage ready")

    assert (d["brief"]["required_complete"], d["architecture"]["required_complete"]) == (8, 4)
    assert d["ready"] == {"analyst": True, "architect": True} and d["challenged"] == {"analyst": True, "architect": True}
    assert d["estimate"]["totals"]["hours"] == 8 and d["estimate"]["problems"] == []
    assert d["challenge"]["ba_on_architecture"] == {"verdict": "ok", "text": "The architecture serves the goal."}
    assert d["challenge"]["architect_on_brief"]["text"] == "The brief is testable."
    assert d["verdict"] == {"best": True, "summary": "Small and clear.", "tradeoffs": ["Floats later"]}
    assert d["runs"]["lead"] and d["runs"]["analyst"] and d["runs"]["architect"]

    # the order of the steps: each agent got the other document, then the other challenge once, then the lead was asked
    calls = f.script.calls
    ch = [(role, t) for role, t in calls if t.startswith("Challenge round")]
    assert sorted(role for role, _ in ch) == ["analyst", "architect"]
    assert "Architecture" in next(t for role, t in ch if role == "analyst") and "ADR-01" in next(t for role, t in ch if role == "analyst")
    assert "# Brief" in next(t for role, t in ch if role == "architect")
    assert "E1-T1" in next(t for role, t in ch if role == "analyst")                # the analyst sees the estimate
    cross = [(role, t) for role, t in calls if "challenged your document" in t]
    assert sorted(role for role, _ in cross) == ["analyst", "architect"] and all("Answer it once in this round." in t for _, t in cross)
    lead = [t for role, t in calls if role == "lead"]
    assert len(lead) == 1 and "Discovery verdict" in lead[0] and "The brief is testable." in lead[0] \
        and "goal_metric_owner" in lead[0] and "Estimate totals" in lead[0]

    # documents are in the project repo and committed
    for name in ("brief.md", "architecture.md", "estimate.yaml", "challenge.md", "verdict.md"):
        assert (f.repo / ".moshpit/discovery" / name).is_file(), name
    log = f.git("log", "--format=%s")
    for msg in ("Update brief: Goal", "Update architecture: Decisions", "Update estimate", "Write challenge: BA on architecture",
                "Write challenge: Architect on brief", "Write verdict"):
        assert msg in log, msg
    assert f.git("status", "--porcelain") == ""
    assert "## best_we_can_ship\n\nyes: Small and clear." in (f.repo / ".moshpit/discovery/verdict.md").read_text()

    # signing raises one phase gate with the checks and the verdict; approving moves to design
    res = f.ok(f.post("/discovery/sign"), 201)
    gates = f.approvals("phase")
    assert len(gates) == 1 and gates[0]["id"] == res["approval"]["id"]
    pl = gates[0]["payload"]
    assert pl["phase_id"] == "discovery" and pl["skipped"] == [] and pl["verdict"]["best"] is True
    assert {c["id"] for c in pl["checks"]} == {"goal_metric_owner", "must_tasks_complete", "task_size", "unknowns_handled",
                                              "out_of_scope", "extras_listed", "owners_dates", "existing_system",
                                              "challenge_done", "verdict"}
    assert all(c["ok"] for c in pl["checks"]), [c for c in pl["checks"] if not c["ok"]]
    f.ok(f.decide(res["approval"]["id"]))
    assert f.phase() == {"discovery": "done", "design": "active", "build": "pending"}
    f.until(lambda: not {"analyst", "architect"} & set(live_roles(f)), "discovery runs stopped")
    assert f.get("/discovery/checks").json()["ok"] is True


def test_the_challenge_round_waits_for_both_agents(flow):
    f = flow

    async def silent_architect(client, text, tools):
        if text.startswith("Challenge round"):
            return                                                   # does not challenge
        await _architect_script(client, text, tools)

    scripted(f, architect=silent_architect)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: f.get("/discovery").json()["challenged"]["analyst"], "analyst challenged")
    assert stage(f) == "challenge"                                   # waits for the architect
    assert not [1 for role, _ in f.script.calls if role == "lead"]
    assert not [1 for _, t in f.script.calls if "challenged your document" in t]


def test_ready_before_the_other_agent_does_not_start_the_challenge(flow):
    f = flow

    async def slow_architect(client, text, tools):
        return None

    scripted(f, architect=slow_architect)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: f.get("/discovery").json()["ready"]["analyst"], "analyst ready")
    assert stage(f) == "working" and not [1 for _, t in f.script.calls if t.startswith("Challenge round")]


def test_reject_sends_the_note_to_both_agents_and_goes_back_to_working(flow):
    f = flow
    scripted(f)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: stage(f) == "ready", "ready")
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    f.ok(f.decide(a["id"], "reject", note="Phase 1 is too big"))
    assert f.phase()["discovery"] == "active" and stage(f) == "working"
    d = f.get("/discovery").json()
    assert d["ready"] == {"analyst": False, "architect": False} and d["challenged"] == {"analyst": False, "architect": False}
    assert d["verdict"] is None
    f.until(lambda: len([1 for _, t in f.script.calls if "Phase 1 is too big" in t]) == 2, "note to both agents")
    assert {role for role, t in f.script.calls if "Phase 1 is too big" in t} == {"analyst", "architect"}
    assert not f.approvals("phase")


def test_send_back_when_the_verdict_is_not_best_resets_and_tells_both_agents(flow):
    """With best=false the next step is "send back", not "sign"; sending back needs no gate."""
    f = flow
    scripted(f)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: stage(f) == "ready", "ready")
    with f.c.app.state.flow.conn() as c:
        p = f.c.app.state.flow.project(c, "demo")
        st = discovery.state(c, p)
        discovery.set_state(c, p, verdict={**st["verdict"], "best": False})
        c.commit()
    assert next_of(f)["action"]["kind"] == "send_back"
    assert f.post("/discovery/send-back", {"note": "  "}).status_code == 422
    f.ok(f.post("/discovery/send-back", {"note": "Align the roadmap with phase 1"}), 201)
    d = f.get("/discovery").json()
    assert d["stage"] == "working" and d["verdict"] is None
    assert d["challenged"] == {"analyst": False, "architect": False}
    f.until(lambda: len([1 for _, t in f.script.calls if "Align the roadmap" in t]) == 2, "note to both agents")
    assert not f.approvals("phase")
    assert "sent back discovery" in [e["action"] for e in f.get("/audit").json()["items"]]


def test_autonomous_mode_raises_the_gate_for_the_lead_after_the_verdict(flow):
    f = flow
    assert f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}).status_code == 200
    scripted(f)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: stage(f) == "ready", "ready")
    gate = f.until(lambda: f.approvals("phase"), "gate raised by moshpit")[0]
    assert gate["mode"] == "lead" and gate["payload"]["verdict"]["best"] is True


def test_human_can_sign_early_and_the_gate_lists_skipped_steps(flow):
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))
    for k, v in {**BRIEF}.items():
        f.c.put(f.p + f"/discovery/sections/{k}", json={"text": v, "complete": True})
    for k, v in ARCH.items():
        f.c.put(f.p + f"/discovery/sections/{k}", json={"text": v, "complete": True})
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    assert a["payload"]["skipped"] == ["challenge", "verdict"]
    chk = {c["id"]: c["ok"] for c in a["payload"]["checks"]}
    assert chk["challenge_done"] is False and chk["verdict"] is False and chk["must_tasks_complete"] is False  # no estimate yet


# acceptance 3: checks ------------------------------------------------------------------------

def put_estimate(f, estimate):
    out = {}

    async def architect(client, text, tools):
        if text.startswith("Discovery for project") and "result" not in out:
            out["result"] = await tools.estimate_write(estimate)

    f.script.on["architect"] = architect
    f.script.on["analyst"] = lambda *a: asyncio.sleep(0)
    f.ok(f.post("/discovery/messages", {"text": "go", "to": "architect"}), 202)
    f.until(lambda: "result" in out, "estimate written")
    return out["result"]


def checks(f):
    return {c["id"]: c for c in f.get("/discovery/checks").json()["checks"]}


def test_must_task_without_input_and_a_48_hour_task_fail_their_checks(flow):
    f = flow
    est = copy.deepcopy(ESTIMATE)
    est["epics"][0]["tasks"] += [
        {"id": "E1-T2", "title": "No input", "role": "backend-dev", "hours": 8, "priority": "must", "output": "x"},
        {"id": "E1-T3", "title": "Too big", "role": "backend-dev", "hours": 48, "priority": "should", "input": "a", "output": "b"}]
    out = put_estimate(f, est)
    assert "E1-T2: a must task needs input" in out and "E1-T3: 48 h is over the limit of 40 h" in out
    c = checks(f)
    assert c["must_tasks_complete"]["ok"] is False and "E1-T2" in c["must_tasks_complete"]["detail"]
    assert c["task_size"]["ok"] is False and "E1-T3" in c["task_size"]["detail"]
    assert f.get("/discovery/checks").json()["ok"] is False
    # fixing the estimate fixes the checks
    est["epics"][0]["tasks"] = est["epics"][0]["tasks"][:1]
    flow_svc = f.c.app.state.flow
    with flow_svc.conn() as conn:
        discovery.write_estimate(conn, None, flow_svc.project(conn, "demo"), est, actor_type="human", actor_id="t")
    c = checks(f)
    assert c["must_tasks_complete"]["ok"] and c["task_size"]["ok"]


def test_estimate_totals_overhead_and_bad_shapes(flow):
    f = flow
    est = copy.deepcopy(ESTIMATE)
    est["epics"][0]["tasks"] += [
        {"id": "E1-T2", "title": "UI", "role": "frontend-dev", "hours": 12, "priority": "should", "input": "a", "output": "b"},
        {"id": "E1-T3", "title": "Docs", "role": "docs-writer", "hours": 20, "priority": "could", "input": "a", "output": "b"},
        {"id": "E1-T4", "title": "Spike", "role": "ghost", "hours": 10, "priority": "must", "input": "a", "output": "b",
         "blocker": "PoC E0-T1"}]
    out = put_estimate(f, est)
    assert "unknown role 'ghost'" in out and "blocker names task E0-T1, which does not exist" in out
    e = f.get("/discovery").json()["estimate"]
    t = e["totals"]
    assert t["hours"] == 50 and t["by_role"] == {"backend-dev": 8, "frontend-dev": 12, "docs-writer": 20, "ghost": 10}
    assert t["by_priority"] == {"must": 18, "should": 12, "could": 20}
    assert t["overhead"]["pm"] == 10 and t["overhead"]["qa"] == 7.5 and t["overhead"]["risk"] == 7.5 and t["overhead"]["total"] == 25
    assert t["total_hours"] == 75 and t["tasks"] == 4 and t["epics"] == 1
    assert checks(f)["unknowns_handled"]["ok"] is False                        # risks not complete, and a missing blocker task
    with pytest.raises(GateError):
        discovery.normalize_estimate({"epics": []})
    with pytest.raises(GateError, match="used twice"):
        discovery.normalize_estimate({"epics": [{"id": "E", "title": "t", "tasks": [
            {"id": "T1", "title": "a"}, {"id": "T1", "title": "b"}]}]})
    with pytest.raises(GateError, match="needs an id"):
        discovery.normalize_estimate({"epics": [{"id": "E", "title": "t", "tasks": [{"title": "a", "owns": ["a.py"]}]}]})


def test_an_estimate_that_cannot_be_read_is_a_clean_error(tmp_path):
    d = discovery.ddir(tmp_path)
    d.mkdir(parents=True)
    discovery.estimate_path(tmp_path).write_bytes(b"api_key: hunter2 \xff\xfe")
    with pytest.raises(GateError) as e:
        discovery.read_estimate(tmp_path)
    assert e.value.status == 422 and e.value.code == "ESTIMATE_UNREADABLE"
    assert "estimate.yaml cannot be read" in e.value.message
    assert str(tmp_path) not in e.value.message and "hunter2" not in e.value.message
    discovery.estimate_path(tmp_path).unlink()
    discovery.estimate_path(tmp_path).mkdir()
    with pytest.raises(GateError) as e:
        discovery.read_estimate(tmp_path)
    assert e.value.code == "ESTIMATE_UNREADABLE" and "IsADirectoryError" in e.value.message


def put_hand_edited(repo, doc):
    """What a person leaves in .moshpit/discovery/estimate.yaml after editing it by hand."""
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    discovery.estimate_path(repo).write_text(yaml.safe_dump(doc, sort_keys=False))


_TASK = {"id": "E1-T1", "title": "Add", "role": "backend-dev", "hours": 3, "priority": "should",
         "input": "a", "output": "b"}
_HOURS_AS_TEXT = {**_TASK, "hours": "3"}
_HOURS_AS_WORDS = {**_TASK, "hours": "ten"}
_NO_ROLE = {k: v for k, v in _TASK.items() if k != "role"}


def estimate_doc(task=None, tasks=True):
    epic = {"id": "E1", "title": "Core"}
    if tasks:
        epic["tasks"] = [dict(_TASK) if task is None else task]
    return {"epics": [epic]}


@pytest.mark.parametrize("written, hours, problems", [
    pytest.param(estimate_doc(), 3.0, [], id="a good task with none of the optional keys"),
    pytest.param(estimate_doc(task=_HOURS_AS_TEXT), 3.0, [], id="hours written as text"),
    pytest.param(estimate_doc(task=_NO_ROLE), 3.0, [], id="a task with no role"),
    pytest.param(estimate_doc(tasks=False), 0.0, [], id="an epic with no tasks"),
    pytest.param(estimate_doc(task=_HOURS_AS_WORDS), 0.0, ["E1-T1: hours are missing"],
                 id="hours that are no number"),
])
def test_a_hand_edited_estimate_that_moshpit_can_read_is_read(flow, repo, written, hours, problems):
    f = flow
    put_hand_edited(repo, written)
    est = f.get("/discovery").json()["estimate"]
    assert est["totals"]["hours"] == hours
    assert est["problems"] == problems
    assert f.get("/discovery/checks").status_code == 200


@pytest.mark.parametrize("written, names", [
    pytest.param({"epics": []}, "epics", id="no epics at all"),
    pytest.param({"epics": [1]}, "epic", id="an epic that is not a mapping"),
    pytest.param({"epics": [{"id": "E1", "title": "Core", "tasks": "T1"}]}, "E1", id="tasks written as text"),
    pytest.param({"epics": [{"id": "E1", "title": "Core", "tasks": [{"title": "Add"}]}]}, "E1", id="a task with no id"),
])
def test_a_hand_edited_estimate_that_has_no_shape_is_a_clean_error(flow, repo, written, names):
    """Discovery and its checks name the epic or the task. An internal error names nothing."""
    f = flow
    put_hand_edited(repo, written)
    for url in ("/discovery", "/discovery/checks"):
        r = f.get(url)
        assert r.status_code == 422, f"{url} gave {r.status_code}: {r.text}"
        err = r.json()["error"]
        assert err["code"] == "BAD_ESTIMATE" and names in err["message"]


@pytest.mark.parametrize("name", ["brief", "architecture", "challenge"])
def test_a_document_saved_in_another_encoding_is_refused_by_name(flow, repo, name):
    """A document a person saved as Latin-1 is refused on the page by the name of the file and by the reason, not by
    an internal error. The refusal holds no path and no text of the file."""
    f = flow
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_bytes("# Title\n\nUn café\n".encode("latin-1"))
    r = f.get("/discovery")
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "DISCOVERY_FILE_UNREADABLE"
    assert err["message"] == f"{name}.md cannot be read: it is not UTF-8 text"
    assert str(repo) not in err["message"] and "café" not in err["message"]


def test_a_document_that_is_a_folder_is_refused_by_name(flow, repo):
    """The same refusal for a document that is not a file at all: the reason of the read, not "not UTF-8"."""
    f = flow
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "brief.md"
    p.unlink(missing_ok=True)
    p.mkdir()
    r = f.get("/discovery")
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "DISCOVERY_FILE_UNREADABLE"
    assert "brief.md cannot be read: IsADirectoryError" in err["message"]
    assert err["message"].count("cannot be read") == 1  # the reason names the file once, not twice
    assert "not UTF-8" not in err["message"] and str(repo) not in err["message"]


@pytest.mark.parametrize("doc, key", [("brief", "goal"), ("architecture", "current_state")])
def test_editing_a_section_of_a_document_that_cannot_be_read_is_refused_by_name(flow, repo, doc, key):
    """The edit reads the document before it writes: a Latin-1 file is refused by its name, as the page refuses it
    (an uncaught read error there is a 500), and the file is left as it was. The same for a completeness-only
    override."""
    f = flow
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    raw = "# Title\n\nUn café\n".encode("latin-1")
    (d / f"{doc}.md").write_bytes(raw)
    for body in ({"text": "A new text for this section.", "complete": True}, {"complete": False}):
        r = f.c.put(f.p + f"/discovery/sections/{key}", json=body)
        assert r.status_code == 422, r.text
        err = r.json()["error"]
        assert err["code"] == "DISCOVERY_FILE_UNREADABLE"
        assert err["message"] == f"{doc}.md cannot be read: it is not UTF-8 text"
        assert str(repo) not in err["message"] and "café" not in err["message"]
    assert (d / f"{doc}.md").read_bytes() == raw  # the refusal wrote nothing


def test_the_fingerprint_and_changed_since_refuse_a_document_that_cannot_be_read(repo):
    """The fingerprint feeds the signatures and the digest; there an unreadable document is refused by its name
    too, not with an internal error. changed_since reads through the fingerprint."""
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    (d / "brief.md").write_bytes("# Title\n\nUn café\n".encode("latin-1"))
    for call in (lambda: discovery.fingerprint(repo), lambda: discovery.changed_since(repo, {})):
        with pytest.raises(GateError) as ei:
            call()
        assert ei.value.status == 422 and ei.value.code == "DISCOVERY_FILE_UNREADABLE"
        assert ei.value.message == "brief.md cannot be read: it is not UTF-8 text"
        assert str(repo) not in ei.value.message and "café" not in ei.value.message


def test_the_roadmap_draft_stays_none_when_the_architecture_cannot_be_read(repo):
    """The draft reads the architecture the way it always did: a Latin-1 file gives no draft, not an error."""
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    (d / "architecture.md").write_bytes("# Title\n\nUn café\n".encode("latin-1"))
    assert roadmap_view.draft(repo) is None


def test_text_checks_owners_dates_existing_system_out_of_scope(flow):
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text, complete=True):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": complete}).status_code == 200

    c = checks(f)
    assert not c["out_of_scope"]["ok"] and not c["existing_system"]["ok"] and c["owners_dates"]["ok"]   # nothing listed yet
    assert c["extras_listed"]["ok"] is False and c["extras_listed"]["warning"] is True
    put("out_of_scope", "- Billing")
    put("current_state", "There is an existing system: the old exporter. We generalise it.")
    put("open_decisions", "- OD-01 Pick the mail provider. owner: Sam Example, date: 2026-02-01\n- OD-02 Pick a name")
    c = checks(f)
    assert c["out_of_scope"]["ok"] and c["existing_system"]["ok"]
    assert not c["owners_dates"]["ok"] and "OD-02" in c["owners_dates"]["detail"]
    put("open_decisions", "- OD-01 Pick the mail provider. owner: Sam Example, date: 2026-02-01")
    put("prework", "- Export of last year's data, owner: Pat Placeholder, date: 2026-02-10")
    assert checks(f)["owners_dates"]["ok"]
    put("current_state", "Greenfield, nothing to reuse.")
    assert checks(f)["existing_system"]["ok"]
    put("current_state", "Python 3.")
    assert not checks(f)["existing_system"]["ok"]
    # an estimate can stay valid while the extras are missing: a warning does not fail the overall result
    put("extras", "- Dark mode")
    assert checks(f)["extras_listed"]["ok"]


def test_no_check_detail_shows_a_section_id(flow):
    """A check detail names sections in plain words — no detail shows an internal section id."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    # the default state fails both section checks: out of scope is empty, and the current state does
    # not mention the existing system
    c = checks(f)
    assert not c["out_of_scope"]["ok"] and not c["existing_system"]["ok"]
    assert c["out_of_scope"]["detail"] == "out of scope is empty"
    assert c["existing_system"]["detail"] == "current state does not mention the existing-system check"
    assert all("_" not in x["detail"] for x in c.values())


def test_owners_dates_skips_closed_decided_and_dref_lines(flow):
    """A line that is no longer open — closed, decided, or pointing at a recorded D-n decision — needs no owner or date."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text, complete=True):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": complete}).status_code == 200

    put("open_decisions", "\n".join([
        "- OD-01 Pick the provider. CLOSED",
        "- OD-02 Pick a name. decided: postpone to Q3",
        "- OD-03 Pick the vendor. see D-4",
    ]))
    put("prework", "- Export last year's data. closed")
    assert checks(f)["owners_dates"]["ok"] is True


@pytest.mark.parametrize("line,settled", [
    # a status marker settles a line, in three shapes: at the start (after the bullet or number, an
    # optional id and optional brackets), as a "Closed:"/"Decided:" label after ". ", "; " or " - ",
    # or at the end after ". ; - – —" or inside a trailing bracket. Markup (**, __, backticks) is
    # removed before matching, and a marker may carry an optional date.
    ("- OD-01: CLOSED", True),
    ("- OD-02 CLOSED. Moving on", True),
    ("- OD-03 Pick X. CLOSED", True),
    ("- Pick Y (decided)", True),
    ("- Decided: use Z", True),
    ("- OD-04 Pick Z. Closed: postpone", True),
    ("- CLOSED - went with Y", True),
    ("- CLOSED (2026-01-02)", True),
    ("- Pick Z. CLOSED (2026-01-02)", True),
    ("- Pick Z. CLOSED 2026-01-02", True),
    ("- [CLOSED] Pick Z", True),
    ("- [decided] Pick Z", True),
    ("- **CLOSED**", True),
    ("- __CLOSED__", True),
    ("- `CLOSED` - went with Y", True),
    ("- Decided on 2026-01-02: use Z", True),
    ("- Decided on 2026-01-02.", True),
    ("OD-02 Pick X. CLOSED", True),  # an OD-n line is kept without a bullet
    # the word anywhere else does not settle a line: only those marker shapes do, with no list of
    # excluded words — a negation, a compound, a question, a metaphor or a plain sentence keeps it open
    ("- OD-05 the price is decided", False),
    ("- OD-06 not decided yet", False),
    ("- OD-07 to be decided", False),
    ("- OD-08 closed-source model?", False),
    ("- the books are closed for now", False),
    ("- Not closed: pick a date", False),
    ("- OD-09 not yet decided", False),
    ("- OD-10 Undecided: pick later", False),
    ("- OD-11 status undecided", False),
    ("- OD-12 Pick a vendor (not decided)", False),
    ("- To be decided: the vendor", False),
    ("- Not yet decided: the vendor", False),
    ("- Nothing has been decided", False),
    ("- Vendor isn't decided", False),
    ("- never decided", False),
    ("- Start once the old account is closed", False),
    ("- Waiting until scope is decided", False),
    ("- Closed? check with finance", False),
    ("- Pick (not decided)", False),
    ("- CLOSED, went with Y", False),  # "," "!" "?" do not settle
    ("- Closed! check", False),
    # the warning names these shapes: a line written each way the warning says is settled
    ("- CLOSED: use Z", True),
    ("- Pick Z (CLOSED)", True),
    # a dash follower needs no space; the bracketed start form takes the same followers, so "?" and
    # "," right after "]" keep the line open
    ("- CLOSED—went with Y", True),
    ("- CLOSED–went with Y", True),
    ("- [CLOSED]? check", False),
    ("- [CLOSED], check", False),
])
def test_owners_dates_settled_means_a_status_marker_only(flow, line, settled):
    """A line is settled only by a status marker — never by the word "closed" or "decided" anywhere in it."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}).status_code == 200

    put("prework", "- Done line. CLOSED")
    put("open_decisions", line)
    # a settled line needs no owner or date; an open line without them is flagged, and the detail names it
    c = checks(f)["owners_dates"]
    assert c["ok"] is settled
    if not settled:
        assert line in c["detail"]


@pytest.mark.parametrize("line,owner", [
    # an @handle is an owner: at the start, after a space, "(" or "[" — with a date the line passes.
    # Dots may sit inside the name, brackets around it are part of the position, and markup is removed
    ("- OD-01 Pick the vendor. @sam, 2026-02-04", True),
    ("- OD-02 Pick the vendor. (@sam) 2026-02-05", True),
    ("- OD-03 Pick the vendor. owner: Sam Example, 2026-02-06", True),
    ("- OD-04 Pick the vendor. owners: Sam Example, 2026-02-07", True),
    ("- OD-09 Pick the vendor. @jan.nowak, 2026-02-12", True),
    ("- OD-10 Pick the vendor. [@sam] 2026-02-13", True),
    ("- OD-11 Pick the vendor. **@sam**, 2026-02-14", True),
    # a handle whose first character is a digit is an owner too, bare and after "owner:"
    ("- OD-12 Pick the vendor. @4dam, 2026-02-15", True),
    ("- OD-13 Pick the vendor. owner: @4dam, 2026-02-16", True),
    # an email or a package name is not: the @ sits inside a word, or the name is followed by "/"
    ("- OD-05 Contact support@example.com, 2026-02-08", False),
    ("- OD-06 Use @types/node, 2026-02-09", False),
    ("- OD-07 Ping @example.com, 2026-02-10", True),  # a dotted handle is an owner, like "@jan.nowak"
    ("- OD-08 Email sales@team, 2026-02-11", False),
])
def test_owners_dates_at_owner_is_a_handle_not_an_email_or_a_package(flow, line, owner):
    """An "@name" counts as an owner at the start, after a space, "(" or "[" — dots may sit inside the
    name; an email ("support@example.com") or a package ("@types/node") does not count; "owners:" counts
    like "owner:"."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}).status_code == 200

    put("prework", "- Done line. CLOSED")
    put("open_decisions", line)
    c = checks(f)["owners_dates"]
    assert c["ok"] is owner
    if not owner:
        assert line[:40] in c["detail"]


@pytest.mark.parametrize("line", [
    "- OD-01 Pick a name. owner: TBD, 2026-02-04",
    "- OD-02 Pick a name. owner: TBC, 2026-02-05",
    "- OD-03 Pick a name. owner: ?, 2026-02-06",
    "- OD-04 Pick a name. owner: none, 2026-02-07",
    "- OD-05 Pick a name. owner: n/a, 2026-02-08",
    "- OD-06 Pick a name. owner: to be decided, 2026-02-09",
    "- OD-07 Pick a name. owner:, 2026-02-10",
    # a placeholder stays a placeholder when something follows it without a comma, when it is wrapped
    # in brackets or markup, when it is a bare "-", as "@tbd", or as the negation "no owner yet"
    "- OD-08 Pick a name. owner: TBD 2026-02-01",
    "- OD-09 Pick a name. owner: TBD (2026-02-04)",
    "- OD-10 Pick a name. owner: to be decided by 2026-02-05",
    "- OD-11 Pick a name. owner: **TBD**, 2026-02-06",
    "- OD-12 Pick a name. owner: [TBD], 2026-02-07",
    "- OD-13 Pick a name. owner: -, 2026-02-08",
    "- OD-14 Pick a name. @tbd, 2026-02-09",
    "- OD-15 Pick a name. no owner yet, 2026-02-10",
    "- OD-16 Pick a name. no owner yet",
    # a date without a comma after the placeholder, brackets or markup that wrap only part of the
    # value, and dashes before it: none of these names an owner
    "- OD-17 Pick a name. owner: [TBD] 2026-02-01",
    "- OD-18 Pick a name. owner: (TBD) by 2026-02-01",
    "- OD-19 Pick a name. owner: [to be decided] 2026-02-01",
    "- OD-20 Pick a name. owner: - 2026-02-01",
    "- OD-21 Pick a name. owner: — TBD, 2026-02-01",
    "- OD-22 Pick a name. owner: – , 2026-02-01",
    "- OD-23 Pick a name. owner: — , 2026-02-01",
    "- OD-24 Pick a name. owner: \"TBD\", 2026-02-01",
    "- OD-25 Pick a name. owner: *TBD*, 2026-02-01",
    "- OD-26 Pick a name. owner: _TBD_ 2026-02-01",
    "- OD-27 Pick a name. owner: <TBD>, 2026-02-01",
    # a date alone is no owner; "@tbd" and "no owner yet" are placeholders after "owner:" too
    "- OD-36 Pick a name. owner: 2026-02-01",
    "- OD-37 Pick a name. owner: @tbd, 2026-02-02",
    "- OD-38 Pick a name. owner: no owner yet, 2026-02-03",
])
def test_owners_dates_placeholder_owners_do_not_count(flow, line):
    """A placeholder — empty, "-", TBD, TBC, ?, none, n/a, "to be decided" — is no owner, even when a
    date follows or the value is wrapped in brackets or markup; "no owner yet" names nobody: with or
    without a date the line stays flagged."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}).status_code == 200

    put("prework", "- Done line. CLOSED")
    put("open_decisions", line)
    c = checks(f)["owners_dates"]
    assert c["ok"] is False and line[:40] in c["detail"]


@pytest.mark.parametrize("line", [
    # the positive owner rule must not reject a real name: markup around it, a bracket or a trailing
    # date, a non-ASCII letter, and a name that merely starts with a placeholder word are all owners
    "- OD-30 Pick a name. owner: Jan Nowak, 2026-02-01",
    "- OD-31 Pick a name. owner: **Jan**, 2026-02-02",
    "- OD-32 Pick a name. owner: (Jan) 2026-02-03",
    "- OD-33 Pick a name. owner: Łukasz, 2026-02-04",
    "- OD-34 Pick a name. owner: Tbdowski, 2026-02-05",
    "- OD-35 Pick a name. owner: Nonet team, 2026-02-06",
])
def test_owners_dates_real_owner_values_survive_the_positive_rule(flow, line):
    """A value that names a person stays an owner under the positive rule: it must start with a letter
    or "@" after the wrapping characters are dropped, and a placeholder word only rejects a value when
    no letter follows it ("Tbdowski" and "Nonet team" are owners, "TBD" is not)."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}).status_code == 200

    put("prework", "- Done line. CLOSED")
    put("open_decisions", line)
    assert checks(f)["owners_dates"]["ok"] is True


def test_owners_dates_reads_the_usual_owner_forms_and_flags_open_lines_without_one(flow):
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text, complete=True):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": complete}).status_code == 200

    # an open line passes when it carries an owner in any of the usual forms, with a date
    put("open_decisions", "\n".join([
        "- OD-04 Pick the provider. owner: Sam Example, date: 2026-02-01",
        "- OD-05 Pick a name. owned by Pat Placeholder, 2026-02-02",
        "- OD-06 Set the price. Sam Example owns it, due 2026-02-03",
        "- OD-07 Pick the vendor. @sam, 2026-02-04",
    ]))
    assert checks(f)["owners_dates"]["ok"] is True

    # an open line without an owner or a date is still flagged, and the detail lists every flagged line
    put("open_decisions", "- OD-08 Pick a name\n- OD-09 Pick the vendor")
    c = checks(f)["owners_dates"]
    assert c["ok"] is False and "OD-08" in c["detail"] and "OD-09" in c["detail"]


def test_owners_dates_warning_names_the_markers_and_the_owner_form(flow):
    """The failing detail tells the writer which markers settle a line and which owner form to use."""
    f = flow
    scripted(f, analyst=lambda *a: asyncio.sleep(0), architect=lambda *a: asyncio.sleep(0))

    def put(key, text):
        assert f.c.put(f.p + f"/discovery/sections/{key}", json={"text": text, "complete": True}).status_code == 200

    put("prework", "- Done line. CLOSED")
    put("open_decisions", "- OD-01 Pick a name")
    detail = checks(f)["owners_dates"]["detail"]
    # the warning names the markers exactly as the rules settle them: the start forms and the two end
    # forms; a line written each way is settled (see the settled table above)
    assert "starts with CLOSED: or Decided:" in detail
    assert "ends with . CLOSED or (CLOSED)" in detail
    assert "owner: <name>" in detail and "@name" in detail
    assert "_" not in detail  # the detail stays plain words, like every other one


def test_analyst_template_uses_the_same_markers_and_owner_form():
    """The prompt that tells agents how to write the pre-work and open-decision lines names the settled
    markers and the owner form the check looks for."""
    from importlib import resources

    from moshpit.safe_read import read_text_safe
    text = read_text_safe(resources.files("moshpit").joinpath("template", "default", "roles", "analyst.md"),
                          follow_symlinks=True)
    assert "CLOSED:" in text and "Decided:" in text
    assert "owner: <name>" in text


# acceptance 4: feasibility -------------------------------------------------------------------

def test_new_design_version_asks_the_architect_for_a_feasibility_note(flow):
    f = flow
    scripted(f)
    f.sign_discovery()
    seen = []

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP if "asks for changes" not in text else MOCKUP + "<!-- 2 -->", "Home")

    async def architect(client, text, tools):
        if text.startswith("Design feasibility"):
            seen.append(text)
            v = int(text.split("version v")[1].split(".")[0])
            await tools.feasibility_write(v, "concerns" if v == 1 else "ok", f"Notes for v{v}.")
            with pytest.raises(GateError, match="verdict must be"):
                await tools.feasibility_write(v, "maybe", "x")
            with pytest.raises(GateError, match="does not exist"):
                await tools.feasibility_write(9, "ok", "x")

    f.script.on["designer"], f.script.on["architect"] = designer, architect
    f.ok(f.post("/design/start"), 201)
    d = f.until(lambda: (x := f.get("/design").json())["versions"] and x["versions"][0]["feasibility"] and x, "feasibility v1")
    fe = d["versions"][0]["feasibility"]
    assert fe["verdict"] == "concerns" and fe["notes"] == "Notes for v1." and fe["agent_id"] == "A-12"
    assert "Design feasibility for project" in seen[0] and "home: Home (.moshpit/design/v1/home.html)" in seen[0]
    assert "ADR-01" in seen[0]                                                  # the architecture travels with the request
    assert json_of(f, "SELECT feasibility FROM design_version WHERE version = 1")["verdict"] == "concerns"
    # v2 asks again; the gate payload carries the note of the approved version
    f.ok(f.post("/design/comments", {"screen": "home", "x": 1, "y": 1, "text": "tweak"}), 201)
    f.ok(f.post("/design/request-changes"), 201)
    d = f.until(lambda: (x := f.get("/design").json())["versions"][1:] and x["versions"][1]["feasibility"] and x, "feasibility v2")
    assert d["versions"][1]["feasibility"]["verdict"] == "ok" and len(seen) == 2
    a = f.ok(f.post("/design/approve", {"version": 2}), 201)["approval"]
    assert a["payload"]["feasibility"]["verdict"] == "ok" and a["payload"]["feasibility"]["notes"] == "Notes for v2."


def json_of(f, query):
    import json
    return json.loads(f.sql(query)[0]["feasibility"])


# acceptance 6: your move ---------------------------------------------------------------------

def next_of(f):
    return f.get("/next").json()


def test_next_start_then_answer_then_sign_then_wait(flow):
    f = flow
    n = next_of(f)
    assert n["phase"] == "discovery" and n["action"]["kind"] == "start" and n["waiting_on"] == "you"
    assert [(p["id"], p["fun"], p["status"]) for p in n["phases"]] == [
        ("discovery", "Soundcheck", "active"), ("design", "Album art", "pending"), ("build", "The tour", "pending")]
    assert n["progress"] == {"done": 0, "total": 12, "label": "0 of 12 brief and architecture sections"}

    # two open analyst questions -> answer, with the count
    tasks = []  # hold the task references: an unreferenced task can be collected before it finishes (RUF006)
    async def asker(client, text, tools):
        tasks.append(asyncio.create_task(tools.ask("Who decides?", [], None, "legal", why="The answer names the decider.")))
        tasks.append(asyncio.create_task(tools.ask("Which phase first?", ["A", "B"], "A", "legal",
                                                   why="The phase decides what is built next.",
                                                   option_effects=["A: build phase A first.", "B: build phase B first."])))

    f.script.on["analyst"] = asker
    f.script.on["architect"] = lambda *a: asyncio.sleep(0)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: len(f.approvals("stuck")) == 2, "two stuck questions")
    n = f.until(lambda: (x := next_of(f))["action"]["kind"] == "answer" and x, "answer card")
    a = n["action"]
    assert a["count"] == 2 and a["title"] == "Answer 2 analyst questions" and a["screen"] == "questions"
    assert a["primary"] == "Answer" and n["waiting_on"] == "you"
    assert len(f.get("/discovery/messages").json()["pending_questions"]) == 2

    # answering one leaves one
    first = f.approvals("stuck")[-1]
    f.ok(f.decide(first["id"], "answer", answer="Sam"))
    n = f.until(lambda: (x := next_of(f))["action"].get("count") == 1 and x, "one question left")
    assert n["action"]["title"] == "Answer 1 analyst question"


def test_next_sign_when_the_phase_gate_is_open_and_wait_when_agents_run(flow):
    f = flow
    scripted(f)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: stage(f) == "ready", "ready")
    n = f.until(lambda: (x := next_of(f))["action"]["kind"] == "sign" and x, "sign card before the gate")
    assert n["action"]["title"] == "Sign the brief, architecture and estimate" and n["progress"]["done"] == 12
    f.ok(f.post("/discovery/sign"), 201)
    n = next_of(f)
    assert n["action"]["kind"] == "sign" and n["action"]["count"] == 1 and n["action"]["screen"] == "discovery"
    assert n["action"]["title"] == "Sign the brief, architecture and estimate" and n["waiting_on"] == "you"


def test_next_wait_while_agents_work(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)

        release = threading.Event()

        async def busy(client, text, tools):
            await hold_open(release)

        f.script.on["analyst"] = f.script.on["architect"] = busy
        try:
            f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
            n = f.until(lambda: (x := next_of(f))["action"]["kind"] == "wait" and x, "wait card")
            assert n["waiting_on"] == "agents" and n["action"]["count"] == 2
            assert n["action"]["title"] == "Nothing for you. 2 agents are on it."
        finally:
            release.set()


def test_next_design_review_and_planning(flow):
    f = flow
    scripted(f)
    f.sign_discovery()
    n = f.until(lambda: (x := next_of(f))["action"]["kind"] == "start_design" and x, "start_design")
    assert n["phase"] == "design" and n["action"]["title"] == "Start the design"
    assert [p["status"] for p in n["phases"]] == ["done", "active", "pending"]

    async def designer(client, text, tools):
        await tools.design_write("home", MOCKUP, "Home")

    f.script.on["designer"] = designer
    f.script.on["architect"] = lambda *a: asyncio.sleep(0)
    f.ok(f.post("/design/start"), 201)
    n = f.until(lambda: (x := next_of(f))["action"]["kind"] == "review_design" and x, "review_design")
    assert n["action"]["title"] == "Review design v1"
    # the architect's feasibility check starts shortly after the last screen: wait for it, or "idle" can be seen
    # in the gap before it starts and the next step reads "wait"
    f.until(lambda: any(r == "architect" and t.startswith("Design feasibility") for r, t in f.script.calls), "feasibility")
    f.until(lambda: not [r for r in f.sql("SELECT status FROM agent WHERE status IN ('starting', 'running')")], "agents idle")
    f.ok(f.decide(f.ok(f.post("/design/approve"), 201)["approval"]["id"]))
    n = next_of(f)
    assert n["phase"] == "build" and n["action"]["kind"] == "plan" and n["action"]["title"] == "Start planning"


def test_unknown_project_is_404(flow):
    assert flow.c.get("/v1/projects/nope/next").status_code == 404
    assert flow.c.get("/v1/projects/nope/discovery").status_code == 404


def test_question_bank_prompt_follows_the_project_type(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    p = repo / ".moshpit" / "project.yaml"
    p.write_text(p.read_text().replace("type: generic", "type: ai"))
    from tests.conftest import run_git
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "ai type")
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on["analyst"] = f.script.on["architect"] = lambda *a: asyncio.sleep(0)
        assert f.get("/discovery").json()["project_type"] == ["ai"]
        f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
        f.until(lambda: len(f.script.calls) == 2, "both prompts")
        by = dict(f.script.calls)
        assert "frozen test set" in by["analyst"] and "labelled" in by["architect"] and "project type 'ai'" in by["analyst"]
    types = discovery.read_bank()
    assert [t["id"] for t in types] == ["generic", "ai", "llm", "integration", "mobile", "small"]


def test_a_question_bank_that_cannot_be_read_is_a_clean_error(tmp_path):
    d = discovery.ddir(tmp_path)
    d.mkdir(parents=True)
    (d / "question-bank.yaml").write_bytes(b"api_key: hunter2 \xff\xfe")
    with pytest.raises(GateError) as e:
        discovery.read_bank(tmp_path)
    assert e.value.status == 422 and e.value.code == "BANK_UNREADABLE"
    assert "question-bank.yaml cannot be read" in e.value.message
    assert str(tmp_path) not in e.value.message and "hunter2" not in e.value.message
    (d / "question-bank.yaml").unlink()
    (d / "question-bank.yaml").mkdir()
    assert discovery.read_bank(tmp_path) == discovery.read_bank(None)     # a directory is not the project's file: the template serves


@pytest.mark.parametrize("bank", ["- hunter2\n", "types: [hunter2\n", "types:\n- name: hunter2\n",
                                  "types: {hunter2: x}\n", "types:\n- id: generic\n  analyst: hunter2\n",
                                  "types:\n- id: generic\n  analyst:\n  - group: [hunter2]\n    questions: [asked thing]\n",
                                  "types:\n- id: generic\n  analyst:\n  - hunter2\n",
                                  "types:\n- id: generic\n  analyst:\n  - group: goal\n    questions: hunter2\n"])
def test_a_broken_question_bank_is_refused_by_name(flow, repo, bank):
    """A hand-edited question-bank.yaml is refused on the route that reads it, by the name of the file and the reason,
    not by a raw AttributeError, ParserError, KeyError or TypeError. The refusal holds no path and no text of the file."""
    f = flow
    d = discovery.ddir(repo)
    d.mkdir(parents=True, exist_ok=True)
    (d / "question-bank.yaml").write_text(bank)
    r = f.post("/discovery/messages", {"text": "go"})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "BANK_UNREADABLE"
    assert "question-bank.yaml cannot be read" in err["message"]
    assert str(repo) not in err["message"] and "hunter2" not in err["message"]


def test_tools_refuse_the_wrong_role_and_the_wrong_stage(flow):
    f = flow
    out = {}

    async def analyst(client, text, tools):
        for name, call in (("verdict", tools.verdict_write(True, "x", [])), ("estimate", tools.estimate_write(ESTIMATE)),
                           ("feasibility", tools.feasibility_write(1, "ok", "x")),
                           ("architecture", tools.architecture_update("decisions", "x", True)),
                           ("challenge", tools.challenge_write("too early", "ok"))):
            try:
                await call
            except (PermissionError, GateError) as e:
                out[name] = type(e).__name__

    async def architect(client, text, tools):
        try:
            await tools.brief_update("goal", "x", True)
        except PermissionError:
            out["brief"] = "PermissionError"

    f.script.on["analyst"], f.script.on["architect"] = analyst, architect
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: len(out) == 6, "refusals")
    assert out == {"verdict": "PermissionError", "estimate": "PermissionError", "feasibility": "PermissionError",
                   "architecture": "PermissionError", "challenge": "GateError", "brief": "PermissionError"}


def test_answered_question_becomes_a_decision_and_reaches_the_other_role(flow):
    """A Discovery answer goes to the decisions file and the other role hears it."""
    from moshpit.flow import po
    f = flow

    async def asker(client, text, tools):
        if text.startswith("FYI"):
            return
        await tools.ask("Who signs off releases?", [], None, "legal", why="The answer names the person who signs.")

    release = threading.Event()

    async def waiter(client, text, tools):
        await hold_open(release)  # stays live so the FYI is sent as a message

    f.script.on["analyst"], f.script.on["architect"] = asker, waiter
    try:
        f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
        q = f.until(lambda: (a := f.approvals("stuck")) and a[-1], "question")
        f.ok(f.decide(q["id"], "answer", answer="The team lead"))
        d = f.until(lambda: (ds := po.list_decisions(f.repo)) and ds[0], "decision")
        assert d["question"] == "Who signs off releases?" and d["answer"] == "The team lead"
        assert "analyst" in d["asked_by"]
        # The architect's turn is live, so the FYI is queued, not sent: it is delivered when the turn ends.
        runs = f.c.app.state.runs

        def queued():
            return [m["text"] for (pid, rid), lv in list(runs.live.items()) if lv.role_id == "architect"
                    for m in runs.outbox(pid, rid)]

        f.until(lambda: any("FYI: the PO answered" in t and "The team lead" in t for t in queued()),
                "FYI queued for the architect")
        assert not any(r == "architect" and "FYI" in t for r, t in f.script.calls)  # nothing slipped past the turn
        release.set()  # the turn ends; the queue is flushed
        f.until(lambda: any(r == "architect" and "FYI: the PO answered" in t and "The team lead" in t
                            for r, t in f.script.calls), "FYI to the architect")
        assert not any(r == "analyst" and "FYI" in t for r, t in f.script.calls)
    finally:
        release.set()


def test_sign_note_becomes_a_decision(flow):
    """The PO's picks at the sign go to the decisions file, so the advisor and Build see them."""
    from moshpit.flow import po
    f = flow
    scripted(f)
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
    f.until(lambda: stage(f) == "ready", "ready")
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    r = f.ok(f.decide(a["id"], note="Picks: 1. small second project. 2. accept the size (invented)."))
    d = po.list_decisions(f.repo)[0]
    assert r["effects"]["decision"] == d["id"] and "accept the size" in d["answer"]
    assert d["question"].startswith("Signing the discovery gate")


def test_next_shows_a_blocked_agent_first(flow):
    """An agent stopped on a tool gate comes before every other card, with how long it waits."""
    from moshpit.gates import approvals
    f = flow
    flow_svc = f.c.app.state.flow
    with flow_svc.conn() as c:
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "spec", "Approve spec R-1: a task", payload={})
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "risky", "Allow Bash(make thing)", agent_id="A-04",
                             payload={"tool": "Bash", "input": {"command": "make thing"}})
        c.commit()
    a = next_of(f)["action"]
    assert a["kind"] == "unblock" and a["title"] == "Planner is waiting for you" and a["count"] == 1
    assert "Allow Bash(make thing)" in a["detail"] and "Waiting 0 min" in a["detail"]
