"""The records name who decided. The decider's own row keeps its actor; the steps moshpit takes because of the
decision name moshpit as the actor and the decider in `detail.approved_by`."""

import asyncio
import contextlib
import contextvars
import json
import threading

import pytest

from moshpit import audit, db, digest, handoff
from moshpit.flow import advisor, po, retry
from moshpit.gates import approvals
from tests.conftest import run_git
from tests.flow_env import PLAN
from tests.raised_gates import open_gate
from tests.test_approvals import LEAD, set_rules
from tests.test_discovery import flow  # noqa: F401  (fixture: a project at Discovery)
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixtures and helper)
from tests.waiting import hold_open

# decider -> (decider_kind, id, approved_by, the "Answered by" of a decision)
DECIDERS = {
    "person": ("human", "po", {"kind": "person", "id": "po"}, "human"),
    "lead": ("lead", LEAD, {"kind": "lead", "id": LEAD}, "lead (autonomous)"),
    "po_agent": ("mcp", "desk", {"kind": "po_agent", "id": "desk"}, "po agent desk"),
    "policy": ("auto", "moshpit", {"kind": "policy", "id": "moshpit"}, "moshpit (automatic by gate policy)"),
}


@contextlib.contextmanager
def connection(f):
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as conn:
        yield conn


def rule(f, gate: str, who: str) -> None:
    mode = {"lead": "lead", "policy": "auto"}.get(who, "human")
    with connection(f) as conn:
        set_rules(conn, "demo", (gate, mode, None, None), autonomy="autonomous" if who == "lead" else "supervised")


def decide(f, aid: str, who: str, outcome: str = "approve", **kw) -> dict:
    """Decide as `who`, with the effects the server runs. A policy has decided already when the gate is raised."""
    kind, by, _, _ = DECIDERS[who]
    flow, fx = f.c.app.state.flow, {}
    kw.setdefault("note", "checked")
    if kind != "auto":
        with connection(f) as conn:
            approvals.decide(conn, f.c.app.state.bus, "demo", aid, outcome, decider_kind=kind, decider_id=by,
                             reason="checked", effects=lambda a: fx.update(flow.after_decision(conn, a)), **kw)
    return fx


def rows(f, since: int = 0) -> list[dict]:
    found = f.sql("SELECT * FROM audit_event WHERE id > ? ORDER BY id", since)
    return [{**r, "detail": json.loads(r["detail"])} for r in found]


def check_steps(found: list[dict], who: str, *actions: str) -> None:
    """Each named step: moshpit did it, the decider approved it. No row says a person did it when no person did."""
    kind, by, approved_by, _ = DECIDERS[who]
    for action in actions:
        step = [r for r in found if r["action"] == action]
        assert step, (action, [r["action"] for r in found])
        for r in step:
            assert (r["actor_type"], r["actor_id"], r["detail"].get("approved_by")) == \
                ("moshpit", "moshpit", approved_by), r
    if kind != "human":
        assert [r for r in found if r["actor_type"] == "human" or (r["detail"].get("approved_by") or {}).get("kind") == "person"] == []


@pytest.mark.parametrize("who", list(DECIDERS))
def test_a_merge_names_who_approved_it(build_flow, data_dir, who):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]  # the specs are approved by a person, before the merge rule of this row
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    rule(f, "merge", who)
    since = rows(f)[-1]["id"]
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    decide(f, res["approval"]["id"], who)
    f.until(lambda: f.task(tid)["status"] == "done", "merged")
    found = [r for r in rows(f, since) if r["action"] in ("merged task", "branch deleted")
             or (r["action"] == "changed task status" and r["detail"]["to"] == "done")]
    check_steps(found, who, "merged task", "changed task status", "branch deleted")


@pytest.mark.parametrize("who", [w for w in DECIDERS if w != "policy"])  # a policy gives no answer
def test_an_answered_question_names_who_answered(manual_flow, who):
    f = manual_flow
    rule(f, "question", who)
    a = f.c.app.state.flow.ask_po("demo", "A-05", "R-1", None, "backend-dev", "Sort the list by name?", "", [], None,
                                  False, "how")["approval"]
    since = rows(f)[-1]["id"]
    decide(f, a["id"], who, "answer", answer="Yes")
    check_steps(rows(f, since)[1:], who, "recorded decision")
    assert po.list_decisions(f.repo)[0]["by"].split(",")[0] == DECIDERS[who][3]


@pytest.mark.parametrize("who", list(DECIDERS))
def test_a_phase_gate_names_who_signed(manual_flow, who):
    f = manual_flow
    rule(f, "phase", who)
    since = rows(f)[-1]["id"]
    with connection(f) as conn:
        conn.execute("UPDATE phase SET status = 'active' WHERE id = 'design'")  # the project is at Build
        out = f.c.app.state.flow._raise_gate(conn, "demo", "phase", "Exit design", payload={"phase_id": "design"})
        conn.commit()
    decide(f, out["approval"]["id"], who, note="Take the second option")
    found = rows(f, since)
    check_steps(found, who, "advanced phase", *([] if who == "policy" else ["recorded decision"]))
    if who != "policy":
        assert po.list_decisions(f.repo)[0]["by"].split(",")[0] == DECIDERS[who][3]


@pytest.fixture
def manual_flow(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def task_in_review(conn, tid: str) -> None:
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
                 " VALUES ('demo',?,?,'build','t','review','task/t','A-05',?)", (tid, db.new_uid(), db.now()))


@pytest.mark.parametrize("who, rounds", [("person", 0), ("lead", 2), ("po_agent", 2), ("policy", 2)])
def test_only_a_persons_approval_sets_the_fix_round_count_back(manual_flow, who, rounds):
    kind, by, _, _ = DECIDERS[who]
    with connection(manual_flow) as conn:
        task_in_review(conn, "T-9")
        for run in ("r1", "r2"):
            audit.record(conn, "demo", "reported review", "task", "T-9", {"verdict": "changes", "run": run},
                         actor_type="agent", actor_id="A-06")
        with audit.approved(kind, by):  # the step that follows an approval
            audit.record(conn, "demo", "changed task status", "task", "T-9", {}, actor_id=by)
            audit.record(conn, "demo", "merge refused", "task", "T-9", {}, actor_type="moshpit", actor_id="moshpit")
        assert retry.changes_in_a_row(conn, "demo", "T-9") == rounds


def test_a_step_an_agent_takes_and_moshpits_own_step_after_a_person_set_nothing_back(manual_flow):
    with connection(manual_flow) as conn:
        task_in_review(conn, "T-9")
        audit.record(conn, "demo", "reported review", "task", "T-9", {"verdict": "changes", "run": "r1"},
                     actor_type="agent", actor_id="A-06")
        audit.record(conn, "demo", "changed task status", "task", "T-9", {}, actor_type="agent", actor_id=LEAD)
        with audit.approved("human", "po"):
            audit.record(conn, "demo", "merge conflict", "task", "T-9", {}, actor_type="moshpit", actor_id="moshpit")
        assert retry.changes_in_a_row(conn, "demo", "T-9") == 1


def test_an_unknown_decider_changes_nothing_and_a_late_step_is_not_approved(conn):
    with audit.approved(None, None):
        audit.record(conn, "demo", "a", "task", "T-1", {}, actor_id="po")
    with audit.approved("lead", LEAD):
        held = contextvars.copy_context()  # a task started here keeps the context
    held.run(audit.record, conn, "demo", "b", "task", "T-1", {}, actor_id="po")
    found = conn.execute("SELECT actor_type, actor_id, detail FROM audit_event ORDER BY id").fetchall()
    assert [(r["actor_type"], r["actor_id"], json.loads(r["detail"])) for r in found] == [("human", "po", {})] * 2


@pytest.mark.parametrize("who, said", [("person", "The PO"), ("lead", "The lead agent"), ("po_agent", "Po agent desk")])
def test_the_planner_hears_who_rejected_the_spec(manual_flow, who, said):
    f, heard = manual_flow, []

    async def planner(client, text, tools):
        heard.append(text)
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    rule(f, "spec", who)
    f.ok(f.post("/planning/start"), 201)
    a = f.until(lambda: f.approvals("spec"), "spec gates")[0]
    decide(f, a["id"], who, "reject")
    f.until(lambda: any(f"{said} rejected the spec of" in t for t in heard), "the planner is told")


def test_a_persons_cover_rule_and_send_back_say_who(manual_flow):
    f = manual_flow
    rule(f, "merge", "person")
    since = rows(f)[-1]["id"]
    a = open_gate(f.c.app, gate="merge", title="Merge T-9", payload={"branch": "task/t"})
    f.ok(f.decide(a["id"], covers="merge T-9"))
    check_steps(rows(f, since), "person", "recorded decision")
    with connection(f) as conn:
        conn.execute("UPDATE phase SET status = 'active' WHERE id = 'discovery'")
        out = f.c.app.state.flow._raise_gate(conn, "demo", "phase", "Exit discovery", payload={"phase_id": "discovery"})
        conn.commit()
    since = rows(f)[-1]["id"]
    f.ok(f.decide(out["approval"]["id"], "reject", note="again"))
    sent = next(r for r in rows(f, since) if r["action"] == "sent back discovery")  # the person's own act
    assert (sent["actor_type"], sent["actor_id"], sent["detail"].get("approved_by")) == ("human", "po", None)


def test_work_started_during_a_decision_begins_without_a_decider(manual_flow):
    flow = manual_flow.c.app.state.flow

    async def step():
        with flow.conn() as c:
            audit.record(c, "demo", "agent step", "task", "T-1", {}, actor_type="agent", actor_id="A-05")
            c.commit()

    async def decision():
        with audit.approved("human", "po"):
            flow._later(step)  # the way every effect of a decision starts its work
            while not manual_flow.sql("SELECT 1 FROM audit_event WHERE action = 'agent step'"):
                await asyncio.sleep(0)

    manual_flow.c.portal.call(decision)
    (row,) = [r for r in rows(manual_flow) if r["action"] == "agent step"]
    assert (row["actor_type"], row["actor_id"], row["detail"]) == ("agent", "A-05", {})


@pytest.mark.parametrize("who, left", [("person", 0), ("lead", 2), ("po_agent", 2), ("policy", 2)])
def test_only_a_persons_approval_gives_the_lead_its_retries_back(manual_flow, who, left):
    kind, by, _, _ = DECIDERS[who]
    with connection(manual_flow) as conn:
        task_in_review(conn, "T-9")
        for _ in range(2):
            audit.record(conn, "demo", "review retried", "task", "T-9", {}, actor_type="agent", actor_id=LEAD)
        with audit.approved(kind, by):
            audit.record(conn, "demo", "changed task status", "task", "T-9", {}, actor_id=by)
        assert retry.lead_retries(conn, "demo", "T-9") == left


def test_a_gate_covered_by_a_recorded_decision_is_the_policys_not_the_leads(manual_flow):
    f = manual_flow
    with connection(f) as conn:
        cover = po.add(conn, dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()),
                       "Allow npm install?", "Yes", kind="gate", by="human", covers="risky Bash(npm install*)")
        audit.record(conn, "demo", "recorded decision", "decision", cover["id"], {"covers": cover["covers"]})
        conn.commit()
    a = open_gate(f.c.app, gate="risky", title="Allow npm install", role="frontend-dev",
                  action="Bash(npm install left-pad)")
    assert a["status"] == "approved" and a["payload"]["covered_by"] == cover["id"]
    since = rows(f)[-1]["id"]
    with connection(f) as conn:  # the effects, as the flow runs them for a gate approved at once
        f.c.app.state.flow.after_decision(conn, {**a, "decision_note": "exception: scope"})
        conn.commit()
    (row,) = [r for r in rows(f, since) if r["action"] == "recorded decision"]
    assert row["detail"]["approved_by"] == {"kind": "policy", "id": cover["id"]}


def test_a_merge_pressed_again_names_who_approved_the_gate(build_flow, data_dir):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    rule(f, "merge", "lead")
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    run_git(f.repo, "checkout", "-q", "-b", "elsewhere")  # the merge is refused until main is checked out again
    assert decide(f, res["approval"]["id"], "lead")["merge"]["outcome"] == "failed"
    run_git(f.repo, "checkout", "-q", "main")
    since = rows(f)[-1]["id"]
    f.ok(f.post(f"/tasks/{tid}/merge"))
    check_steps(rows(f, since), "lead", "merged task", "branch deleted")


@pytest.mark.parametrize("payload, outcome, kw", [
    ({"question": "Which list first?", "kind": "how"}, "answer", {"answer": "Names"}),
    ({"question": "Which list first?", "kind": "how", "number": 1, "suggested_answer": "Names"}, "reject", {}),
], ids=["answered", "rejected of a batch"])
def test_the_decisions_file_names_a_po_agent_for_an_agents_question(manual_flow, payload, outcome, kw):
    f = manual_flow
    a = open_gate(f.c.app, gate="stuck", title="Question", agent_id="A-05", run_id="A-05.9", payload=payload)
    decide(f, a["id"], "po_agent", outcome, **kw)
    assert po.list_decisions(f.repo)[0]["by"].split(",")[0] == "po agent desk"


def test_discovery_sent_back_names_who_sent_it(manual_flow):
    f, heard = manual_flow, []

    async def analyst(client, text, tools):
        heard.append(text)

    f.script.on["analyst"] = f.script.on["architect"] = analyst
    with connection(f) as conn:
        conn.execute("UPDATE phase SET status = 'active' WHERE id = 'discovery'")
        out = f.c.app.state.flow._raise_gate(conn, "demo", "phase", "Exit discovery", payload={"phase_id": "discovery"})
        conn.commit()
    decide(f, out["approval"]["id"], "po_agent", "reject")
    f.until(lambda: any("Po agent desk sent Discovery back" in t for t in heard), "the notice")


def test_the_asking_planner_hears_who_answered(manual_flow):
    f, heard = manual_flow, []

    async def planner(client, text, tools):
        heard.append(text)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    run = f.until(lambda: f.sql("SELECT r.id, r.agent_id FROM run r JOIN agent a ON a.project_id = r.project_id AND"
                                " a.id = r.agent_id WHERE a.role_id = 'planner'"), "planner run")[0]
    a = f.c.app.state.flow.ask_po("demo", run["agent_id"], run["id"], None, "planner", "Which first?", "", [], None,
                                  False, "how")["approval"]
    decide(f, a["id"], "po_agent", "answer", answer="Names")
    f.until(lambda: any("Po agent desk answered your question" in t for t in heard), "the asker is told")


def test_the_other_discovery_role_hears_who_answered(flow):  # noqa: F811
    f, release = flow, threading.Event()

    async def asker(client, text, tools):
        if not text.startswith("FYI"):
            await tools.ask("Who signs off releases?", [], None, "how", why="The answer names the person who signs.")

    async def waiter(client, text, tools):
        await hold_open(release)  # stays live so the FYI is sent to it

    f.script.on["analyst"], f.script.on["architect"] = asker, waiter
    try:
        f.ok(f.post("/discovery/messages", {"text": "go"}), 202)
        q = f.until(lambda: (a := f.approvals("stuck")) and a[-1], "question")
        decide(f, q["id"], "po_agent", "answer", answer="Sam")
        runs = f.c.app.state.runs
        f.until(lambda: any("FYI: po agent desk answered the analyst" in m["text"]
                            for (pid, rid), lv in list(runs.live.items()) if lv.role_id == "architect"
                            for m in runs.outbox(pid, rid)), "the other role is told")
    finally:
        release.set()


# the "Answered by" of a decision -> what the decision list given to agents says after it
SAID = {"human": "human", "lead (autonomous)": "lead (autonomous)", "po agent desk": "po agent desk",
        "moshpit (covered by D-1)": "moshpit (covered by D-1)", "": ""}


def test_the_decision_lists_for_agents_name_who_made_each_decision(manual_flow):
    f = manual_flow
    with connection(f) as conn:
        project = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        ids = {by: po.add(conn, project, f"Question {n}?", "Yes", by=by)["id"] for n, by in enumerate(SAID)}
        conn.commit()
        texts = {"prompt": po.prompt_block(f.repo), "digest": digest.build_digest(conn, "demo"),
                 "advisor": advisor.prompt(conn, project, [])}
    for name, text in texts.items():
        assert "by the PO" not in text and "PO decisions and" not in text and "## PO decisions" not in text, name
        for by, said in SAID.items():
            (line,) = [x for x in text.splitlines() if x.startswith(f"- {ids[by]} (")]
            tag = f", by {said}" if said else ""  # before the text, so that an answer cannot pass for it
            assert line.startswith(f"- {ids[by]} (question{tag}): Question ") and line.endswith("-> Yes"), (name, line)


@pytest.mark.parametrize("who", ["person", "lead", "po_agent"])
def test_the_note_at_a_phase_sign_is_not_called_the_pos(manual_flow, who):
    f = manual_flow
    rule(f, "phase", who)
    with connection(f) as conn:
        conn.execute("UPDATE phase SET status = 'active' WHERE id = 'design'")
        out = f.c.app.state.flow._raise_gate(conn, "demo", "phase", "Exit design", payload={"phase_id": "design"})
        conn.commit()
    decide(f, out["approval"]["id"], who, note="Take the second option")
    d = po.list_decisions(f.repo)[0]
    assert (d["question"], d["by"].split(",")[0]) == ("Signing the design gate: notes and picks", DECIDERS[who][3])


def covering(f, covers: str) -> str:
    """A person's recorded decision that covers `covers`."""
    with connection(f) as conn:
        d = po.add(conn, dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()),
                   "May this go ahead?", "Yes", kind="gate", by="human", covers=covers)
        audit.record(conn, "demo", "recorded decision", "decision", d["id"], {"covers": d["covers"]})
        conn.commit()
    return d["id"]


def test_a_covered_spec_gate_names_the_policy_for_the_steps_that_follow(manual_flow):
    f = manual_flow

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    did = covering(f, "spec R-1")
    since = rows(f)[-1]["id"]
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: any(t["status"] == "ready" for t in f.get("/tasks").json()["items"]), "the task is ready")
    (row,) = [r for r in rows(f, since) if r["action"] == "changed task status" and r["detail"]["to"] == "ready"]
    assert (row["actor_type"], row["detail"]["approved_by"]) == ("moshpit", {"kind": "policy", "id": did})


def test_a_covered_merge_pressed_again_names_the_policy(build_flow, data_dir):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    did = covering(f, f"merge {tid}")
    run_git(f.repo, "checkout", "-q", "-b", "elsewhere")  # the merge is refused until main is checked out again
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    assert res["approval"]["payload"]["covered_by"] == did and f.task(tid)["status"] != "done"
    run_git(f.repo, "checkout", "-q", "main")
    since = rows(f)[-1]["id"]
    f.ok(f.post(f"/tasks/{tid}/merge"))
    found = [r for r in rows(f, since) if r["action"] in ("merged task", "branch deleted")]
    assert [r["detail"]["approved_by"] for r in found] == [{"kind": "policy", "id": did}] * 2


def test_a_covered_gate_reads_the_same_in_the_decisions_file_and_the_digest(manual_flow):
    f = manual_flow
    did = covering(f, "risky Bash(npm install*)")
    a = open_gate(f.c.app, gate="risky", title="Allow npm install", role="frontend-dev",
                  action="Bash(npm install left-pad)")
    with connection(f) as conn:
        f.c.app.state.flow.after_decision(conn, {**a, "decision_note": "exception: scope"})
        conn.commit()
        text = digest.build_digest(conn, "demo")
    entry = po.list_decisions(f.repo)[0]
    assert (entry["by"].split(",")[0], entry["authority"], entry["lead"]) == \
        (f"moshpit (covered by {did})", f"covered by {did}", False)
    (line,) = [x for x in text.splitlines() if x.startswith(f"- {a['id']} approved by")]
    assert line.startswith(f"- {a['id']} approved by moshpit (covered by {did}): ")


def test_the_digests_audit_lines_say_who_a_step_was_decided_by(manual_flow):
    with connection(manual_flow) as conn:
        for tid, (kind, by) in enumerate([("human", "po"), ("lead", LEAD), ("auto", "D-1"), ("auto", "moshpit"),
                                          (None, None)]):
            with audit.approved(kind, by):
                audit.record(conn, "demo", "step", "task", f"T-{tid}", {}, actor_id="po")
        lines = [x for x in digest.build_digest(conn, "demo").splitlines() if " step task T-" in x]
    assert [x.split(" step task ")[1] for x in reversed(lines)] == [
        "T-0 decided by person po", f"T-1 decided by lead {LEAD}", "T-2 decided by moshpit (covered by D-1)",
        "T-3 decided by policy moshpit", "T-4"]


def test_the_next_write_gives_an_old_decisions_file_the_neutral_header(manual_flow):
    f = manual_flow
    old = po.path(f.repo)
    old.parent.mkdir(exist_ok=True)
    old.write_text("# Decisions\n\nAnswers of the product owner. Newest first.\n\n### D-1: Old?\n- Answer: Yes\n")
    with connection(f) as conn:
        po.add(conn, dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()), "New?", "No", by="human")
        conn.commit()
    head = old.read_text().split("###")[0]
    assert "Decisions of this project, each with who made it." in head and "product owner" not in head
    assert [d["question"] for d in po.list_decisions(f.repo)] == ["New?", "Old?"]


def test_a_question_an_agent_rejects_without_a_note_is_not_left_by_the_po(manual_flow):
    f = manual_flow
    a = open_gate(f.c.app, gate="question", title="Question", agent_id="A-05", run_id="A-05.9",
                  payload={"question": "Which list first?", "kind": "how"})
    decide(f, a["id"], "po_agent", "reject", note="")
    assert po.list_decisions(f.repo)[0]["answer"] == "Not answered: it is left to you"


def test_the_handoff_note_does_not_call_a_covered_gate_the_leads(manual_flow):
    f = manual_flow
    did = covering(f, "risky Bash(npm install*)")
    a = open_gate(f.c.app, gate="risky", title="Allow npm install", role="frontend-dev",
                  action="Bash(npm install left-pad)")
    with connection(f) as conn:
        text = handoff.build_handoff(conn, "demo", reason="test")
    assert f"{a['id']} (approved, moshpit (covered by {did}))" in text


def test_only_the_gate_moshpit_answered_from_a_decision_is_the_policys():
    """moshpit stores a covered gate as decided by "lead"; a lead agent has its own id and stays the decider."""
    gate = {"decider_kind": "lead", "payload": '{"covered_by": "D-1"}'}
    assert audit.decider_of({**gate, "decided_by": "lead"}) == ("auto", "D-1")
    assert audit.decider_of({**gate, "decided_by": LEAD}) == ("lead", LEAD)


def test_the_planner_gets_the_option_a_person_chose_as_the_note(manual_flow):
    """The card of a spec approval sends an option that does not approve as the note of a rejection."""
    f, heard = manual_flow, []

    async def planner(client, text, tools):
        heard.append(text)
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    rule(f, "spec", "person")
    f.ok(f.post("/planning/start"), 201)
    a = f.until(lambda: f.approvals("spec"), "spec gates")[0]
    f.ok(f.decide(a["id"], "reject", note="Mark with a ! instead of a *"))
    f.until(lambda: any("The note:\n\nMark with a ! instead of a *" in t for t in heard), "the planner is told")
