"""The records name who decided. The decider's own row keeps its actor; the steps moshpit takes because of the
decision name moshpit as the actor and the decider in `detail.approved_by`."""

import contextlib
import contextvars
import json

import pytest

from moshpit import audit, db
from moshpit.flow import po, retry
from moshpit.gates import approvals
from tests.flow_env import PLAN
from tests.raised_gates import open_gate
from tests.test_approvals import LEAD, set_rules
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixtures and helper)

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
