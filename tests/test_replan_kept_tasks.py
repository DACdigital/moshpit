"""What a replan does to a task it keeps: which get the new words, and which get a card again."""

import contextlib
import copy
import sqlite3
from types import SimpleNamespace

import pytest

from moshpit import audit
from moshpit.events import EventBus
from moshpit.flow import plan
from moshpit.flow.service import FlowService
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_approvals import set_rules
from tests.test_flow import plan_db  # noqa: F401  (fixture)


def task(title, covers, **more):
    return {"title": title, "owns": [f"{title}.py"], "description": f"Old {title}.", "covers": covers, **more}


def roadmap(spec, *tasks):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": spec, "tasks": list(tasks)}]}]}


OLD, NEW = "1. add works.\n2. help lists add.", "1. add works.\n2. help lists add first."
NEWER = "1. add works.\n2. help lists add last."
FIRST = roadmap(OLD, task("a", "1"), task("b", "2"))


def write(db, doc):
    conn, project = db
    plan.write_plan(conn, EventBus(), project, copy.deepcopy(doc), agent_id=None)


def decide(db, task_id, outcome, by="human"):
    conn, _ = db
    card = conn.execute("SELECT id FROM approval WHERE task_id = ? AND status = 'open'", (task_id,)).fetchone()
    who = {"human": "po", "mcp": "outside", "lead": lead_of(conn) if by == "lead" else None}[by]
    approvals.decide(conn, EventBus(), "demo", card["id"], outcome, decider_kind=by, decider_id=who, note="n",
                     reason="r")
    return card["id"]


def lead_of(conn):
    have = conn.execute("SELECT id FROM agent WHERE role_id = 'lead'").fetchone()
    if not have:
        conn.execute("INSERT INTO agent (project_id, id, uid, role_id, kind, status) VALUES"
                     " ('demo', 'lead-1', 'lead-1', 'lead', 'lead', 'idle')")
        conn.commit()
    return have["id"] if have else "lead-1"


def status(db, tid):
    return tasks_of(db)[tid][0]


def changed_cards(db):
    return [(r["mode"], r["held_tasks"]) for r in db[0].execute(
        "SELECT mode, json_extract(payload, '$.held_tasks') AS held_tasks FROM approval WHERE status = 'open'"
        " AND json_extract(payload, '$.changed')")]


def refuse(db, how):
    """A no to the spec of T-1: rule `auto` approves first where a person reverses that."""
    conn = db[0]
    if how == "reversed":
        set_rules(conn, "demo", ("spec", "auto", None, None), default="auto")
        write(db, FIRST)
        card = conn.execute("SELECT id FROM approval WHERE task_id = 'T-1'").fetchone()["id"]
        approvals.reverse(conn, EventBus(), "demo", card, decider_id="po")
    else:
        set_rules(conn, "demo", ("spec", "lead", None, None)) if how == "lead" else None
        write(db, FIRST)
        decide(db, "T-1", "reject", by=how)


@pytest.mark.parametrize("new_task", [True, False], ids=["beside-a-new-task", "alone"])
@pytest.mark.parametrize("rule", ["auto", "lead"])
@pytest.mark.parametrize("how", ["human", "mcp", "reversed"])
def test_a_persons_no_is_undone_only_by_a_person(plan_db, how, rule, new_task):  # noqa: F811
    refuse(plan_db, how)
    set_rules(plan_db[0], "demo", ("spec", rule, None, None))
    write(plan_db, again(NEW, third=new_task))
    assert status(plan_db, "T-1") == "spec"
    assert [(mode, "T-1" in held) for mode, held in changed_cards(plan_db)] == [("human", True)]


@pytest.mark.parametrize("rule", ["auto", "human"])
@pytest.mark.parametrize("how", ["human", "lead", "reversed"])
def test_a_refused_task_is_not_asked_again_for_the_same_spec(plan_db, how, rule):  # noqa: F811
    refuse(plan_db, how)
    set_rules(plan_db[0], "demo", ("spec", rule, None, None))
    write(plan_db, again(OLD, third=True))
    assert status(plan_db, "T-1") == "spec" and "T-1" not in open_cards(plan_db)
    assert not changed_cards(plan_db)


def test_a_lead_rejection_is_asked_again_as_the_rules_say(plan_db):  # noqa: F811
    refuse(plan_db, "lead")
    set_rules(plan_db[0], "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, again(NEW, third=True))
    assert status(plan_db, "T-1") == "ready"


def test_going_back_to_a_refused_text_asks_nothing(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    decide(plan_db, "T-1", "reject")
    decide(plan_db, "T-2", "approve")
    write(plan_db, again(NEW))
    card = plan_db[0].execute("SELECT id FROM approval WHERE status = 'open'").fetchone()["id"]
    approvals.decide(plan_db[0], EventBus(), "demo", card, "reject", decider_kind="human", decider_id="po", note="n")
    write(plan_db, again(OLD, third=True))
    assert status(plan_db, "T-1") == "spec" and "T-1" not in str(changed_cards(plan_db))


@pytest.mark.parametrize("over", ["approved", "reject-reversed"])
def test_a_no_that_was_taken_back_counts_no_more(plan_db, over):  # noqa: F811
    refuse(plan_db, "human" if over == "approved" else "lead")
    conn = plan_db[0]
    if over == "approved":  # a person approves the new text
        write(plan_db, again(NEW))
        card = conn.execute("SELECT id FROM approval WHERE status = 'open' AND json_extract(payload, '$.changed')")
        approvals.decide(conn, EventBus(), "demo", card.fetchone()["id"], "approve", decider_kind="human",
                         decider_id="po")
    else:
        card = conn.execute("SELECT id FROM approval WHERE status = 'rejected'").fetchone()["id"]
        approvals.reverse(conn, EventBus(), "demo", card, decider_id="po")
    set_rules(conn, "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, again(NEWER))
    assert status(plan_db, "T-1") == "ready"


def test_a_later_replan_keeps_the_card_of_a_refused_task_for_a_person(plan_db):  # noqa: F811
    refuse(plan_db, "human")
    write(plan_db, again(NEW, third=True))
    set_rules(plan_db[0], "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, again(NEWER, third=True))
    assert status(plan_db, "T-1") == "spec"


def test_a_description_without_the_spec_line_is_left_alone(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    plan_db[0].execute("UPDATE task SET description = 'Person: keep the --json flag.' WHERE id = 'T-1'")
    plan_db[0].commit()
    write(plan_db, again(NEW))
    assert tasks_of(plan_db)["T-1"][1] == "Person: keep the --json flag."


def open_cards(db):
    return sorted(r[0] for r in db[0].execute("SELECT task_id FROM approval WHERE status = 'open'"))


def tasks_of(db):
    return {r["id"]: (r["status"], r["description"]) for r in db[0].execute("SELECT * FROM task")}


def set_status(db, tid, status):
    db[0].execute("UPDATE task SET status = ? WHERE id = ?", (status, tid))
    db[0].commit()


def again(spec, *, words="New", third=False):
    kept = [task("a", "1", description=f"{words} a." if words else ""), task("b", "2")]
    if third:  # a new task of the item takes the criterion of b
        kept = [kept[0], task("b", ""), task("c", "2")]
    return roadmap(spec, *kept)


@pytest.mark.parametrize("status, spec, words, expected", [
    ("spec", NEW, "New", "New a."),
    ("ready", NEW, "New", "New a."),
    ("spec", OLD, "New", "Old a."),   # the spec stands: so does the text
    ("spec", NEW, "", "Old a."),      # nothing newer was sent
    ("done", NEW, "New", "Old a."),   # built: its text is a record
], ids=["in-spec", "ready", "spec-unchanged", "no-text-sent", "done"])
def test_which_task_gets_the_new_text(plan_db, status, spec, words, expected):  # noqa: F811
    write(plan_db, FIRST)
    set_status(plan_db, "T-1", status)
    write(plan_db, again(spec, words=words))
    assert tasks_of(plan_db)["T-1"][1] == f"{expected}\n\nSpec: .moshpit/specs/R-1.md"


def test_what_moshpit_added_to_a_task_stays(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    plan_db[0].execute("UPDATE task SET description = description || ' Added later.' WHERE id = 'T-1'")
    plan_db[0].commit()
    write(plan_db, again(NEW))
    assert tasks_of(plan_db)["T-1"][1] == "New a.\n\nSpec: .moshpit/specs/R-1.md Added later."


@pytest.mark.parametrize("spec, cards, states", [
    (NEW, ["T-2", "T-3"], ["spec", "spec", "spec"]),   # the sent back and the ready one wait for the new text
    (OLD, ["T-3"], ["spec", "ready", "spec"]),         # the refused text stands: nothing is asked again
], ids=["spec-changed", "spec-unchanged"])
def test_which_older_task_gets_a_card_beside_a_new_task(plan_db, spec, cards, states):  # noqa: F811
    write(plan_db, FIRST)
    decide(plan_db, "T-1", "reject")
    decide(plan_db, "T-2", "approve")
    write(plan_db, again(spec, third=True))
    assert open_cards(plan_db) == cards
    assert [tasks_of(plan_db)[t][0] for t in ("T-1", "T-2", "T-3")] == states


@pytest.mark.parametrize("spec", [OLD, NEW], ids=["spec-unchanged", "spec-changed"])
def test_a_task_with_an_open_card_gets_no_second_one(plan_db, spec):  # noqa: F811
    write(plan_db, FIRST)
    write(plan_db, again(spec, third=True))
    assert open_cards(plan_db) == ["T-1", "T-2", "T-3"] and not changed_cards(plan_db)


def test_a_new_task_that_needs_no_card_is_not_held_with_the_older_ones(plan_db):  # noqa: F811
    set_rules(plan_db[0], "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, FIRST)
    write(plan_db, again(NEW, third=True))
    moves = plan_db[0].execute("SELECT object_id FROM audit_event WHERE action = 'changed task status' AND"
                               " json_extract(detail, '$.from') = 'ready'").fetchall()
    assert sorted(r[0] for r in moves) == ["T-1", "T-2"] and tasks_of(plan_db)["T-3"][0] == "ready"


def test_built_tasks_get_no_card_beside_a_new_task(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    for tid, status in (("T-1", "done"), ("T-2", "backlog")):
        decide(plan_db, tid, "approve")
        set_status(plan_db, tid, status)
    write(plan_db, again(NEW, third=True))
    assert open_cards(plan_db) == ["T-3"]


def test_tasks_of_a_rejected_changed_spec_get_a_card_again(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    for tid in ("T-1", "T-2"):
        decide(plan_db, tid, "approve")
    write(plan_db, again(NEW))
    conn = plan_db[0]
    card = conn.execute("SELECT id FROM approval WHERE status = 'open'").fetchone()
    approvals.decide(conn, EventBus(), "demo", card["id"], "reject", decider_kind="human", decider_id="po", note="n")
    set_status(plan_db, "T-1", "backlog")  # the rejected card names T-1; T-2 is only in its held list
    write(plan_db, again(NEWER, third=True))
    held = conn.execute("SELECT json_extract(payload, '$.held_tasks') FROM approval WHERE status = 'open'"
                        " AND json_extract(payload, '$.changed')").fetchone()
    assert held and held[0] == '["T-2"]'


def left(db, spec=NEW, how="human", rule="human"):
    """T-1 refused, then the spec was written again and approved on the card of a new task. An earlier version
    raised no card for T-1."""
    refuse(db, how)
    conn = db[0]
    set_rules(conn, "demo", ("spec", "human", None, None))
    if "T-2" in open_cards(db):
        decide(db, "T-2", "approve")
    write(db, again(spec, third=True))
    conn.execute("DELETE FROM approval WHERE status = 'open' AND json_extract(payload, '$.changed')")
    conn.commit()
    decide(db, "T-3", "approve")
    set_rules(conn, "demo", ("spec", rule, None, None))


def look(db, times=2):  # the later looks add nothing
    for _ in range(times):
        plan.ask_for_left_specs(db[0], EventBus(), "demo")


@pytest.mark.parametrize("change, cards", [
    ("SELECT 1", ["T-1"]),
    ("UPDATE spec SET status = 'draft'", []),                            # the planner has it again
    ("DELETE FROM approval WHERE task_id = 'T-1'", []),                  # nobody refused it
    ("UPDATE project SET repo_path = '/nowhere'", []),                    # what was refused cannot be read
], ids=["left", "spec-draft", "no-card", "text-unknown"])
def test_a_task_left_in_spec_gets_one_card(plan_db, change, cards):  # noqa: F811
    left(plan_db)
    plan_db[0].execute(change)
    plan_db[0].commit()
    look(plan_db)
    assert open_cards(plan_db) == cards


@pytest.mark.parametrize("how", ["human", "reversed"])
def test_the_card_for_a_refused_task_is_for_a_person(plan_db, how):  # noqa: F811
    left(plan_db, how=how, rule="auto")
    look(plan_db)
    assert status(plan_db, "T-1") == "spec" and changed_cards(plan_db) == [("human", '["T-1"]')]


@pytest.mark.parametrize("how", ["human", "lead"])
def test_the_same_spec_gets_no_card_at_start(plan_db, how):  # noqa: F811
    left(plan_db, spec=OLD, how=how)
    look(plan_db)
    assert not open_cards(plan_db) and "rewritten" not in tasks_of(plan_db)["T-1"][1]


@pytest.mark.parametrize("rule, fails", [("deny", False), ("human", True)], ids=["denied", "raise-fails"])
def test_no_note_without_a_card(plan_db, rule, fails):  # noqa: F811
    left(plan_db, how="lead", rule=rule)
    before = tasks_of(plan_db)["T-1"]
    if fails:
        plan_db[0].execute("CREATE TRIGGER no_card BEFORE INSERT ON approval BEGIN SELECT RAISE(ABORT, 'no'); END")
        plan_db[0].commit()
    for _ in range(3):
        with contextlib.suppress(sqlite3.Error):
            look(plan_db, times=1)
        plan_db[0].rollback()  # what the caller does after a failure
    assert tasks_of(plan_db)["T-1"] == before and not open_cards(plan_db)


def test_the_note_leaves_when_the_text_is_replaced(plan_db):  # noqa: F811
    left(plan_db)
    look(plan_db)
    write(plan_db, again(NEWER, words="Newest", third=True))
    assert tasks_of(plan_db)["T-1"][1] == "Newest a.\n\nSpec: .moshpit/specs/R-1.md"


def test_a_project_that_fails_at_start_leaves_nothing_half_done_and_stops_no_other(plan_db, monkeypatch):  # noqa: F811
    left(plan_db)
    conn = plan_db[0]
    row = dict(conn.execute("SELECT * FROM project").fetchone()) | {"id": "aaa", "uid": "other", "repo_path": "/nowhere"}
    conn.execute(f"INSERT INTO project ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    conn.commit()
    real = plan.ask_for_left_specs

    def fails_for_the_first(c, bus, pid):
        if pid != "aaa":
            return real(c, bus, pid)
        c.execute("UPDATE task SET description = 'half done' WHERE id = 'T-1'")
        raise RuntimeError("no card")

    monkeypatch.setattr(plan, "ask_for_left_specs", fails_for_the_first)
    FlowService._ask_left_specs(SimpleNamespace(conn=lambda: contextlib.nullcontext(conn), bus=EventBus()))
    assert open_cards(plan_db) == ["T-1"] and "half done" not in tasks_of(plan_db)["T-1"][1]


def open_changed(db):
    return [r["id"] for r in db[0].execute("SELECT id FROM approval WHERE status = 'open' AND"
                                           " json_extract(payload, '$.changed') ORDER BY rowid")]


def answer(db, card, outcome, by="human"):
    who = {"human": "po", "mcp": "outside", "lead": lead_of(db[0]) if by == "lead" else None}[by]
    approvals.decide(db[0], EventBus(), "demo", card, outcome, decider_kind=by, decider_id=who, note="n", reason="r")


def two_cards(db):
    """T-1 and T-2 are approved, then two replans leave two open cards that both hold them."""
    write(db, FIRST)
    for tid in ("T-1", "T-2"):
        decide(db, tid, "approve")
    set_rules(db[0], "demo", ("spec", "lead", None, None))
    write(db, again(NEW))
    write(db, again(NEWER))
    return open_changed(db)


@pytest.mark.parametrize("by, outcome", [("lead", "approve"), ("mcp", "approve"), ("mcp", "withdraw")])
@pytest.mark.parametrize("no", ["human", "mcp"])
def test_no_agent_releases_a_task_a_person_refused_on_another_card(plan_db, no, by, outcome):  # noqa: F811
    older, newer = two_cards(plan_db)
    if outcome == "withdraw":  # only the card of the current text gives its tasks back
        older, newer = newer, older
    answer(plan_db, newer, "reject", by=no)
    with pytest.raises(GateError) as refused:
        answer(plan_db, older, outcome, by=by)
    plan_db[0].rollback()
    assert refused.value.code == "HUMAN_ONLY"
    assert status(plan_db, "T-1") == "spec" and older in open_changed(plan_db)


@pytest.mark.parametrize("outcome", ["approve", "withdraw"])
def test_a_person_releases_a_task_they_refused(plan_db, outcome):  # noqa: F811
    older, newer = two_cards(plan_db)
    if outcome == "withdraw":
        older, newer = newer, older
    answer(plan_db, newer, "reject")
    answer(plan_db, older, outcome)
    assert status(plan_db, "T-1") == "ready"


def test_a_no_said_after_another_card_was_approved_still_counts(plan_db):  # noqa: F811
    older, newer = two_cards(plan_db)
    answer(plan_db, newer, "approve", by="lead")
    answer(plan_db, older, "reject")
    set_rules(plan_db[0], "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, again(OLD))
    assert status(plan_db, "T-1") == "spec" and [m for m, _ in changed_cards(plan_db)] == ["human"]


def test_overturning_one_no_leaves_the_persons_other_no(plan_db):  # noqa: F811
    older, newer = two_cards(plan_db)
    answer(plan_db, older, "reject", by="lead")
    answer(plan_db, newer, "reject")
    approvals.reverse(plan_db[0], EventBus(), "demo", older, decider_id="po")
    set_rules(plan_db[0], "demo", ("spec", "auto", None, None), default="auto")
    write(plan_db, again(OLD))
    assert status(plan_db, "T-1") == "spec" and [m for m, _ in changed_cards(plan_db)] == ["human"]


def test_any_spec_card_for_a_refused_task_is_for_a_person(plan_db):  # noqa: F811
    refuse(plan_db, "human")
    conn = plan_db[0]
    set_rules(conn, "demo", ("spec", "auto", None, None), default="auto")
    res = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve", task_id="T-1", role="planner")
    assert res.outcome == "pending" and res.approval["mode"] == "human" and status(plan_db, "T-1") == "spec"


def test_a_task_the_lead_took_back_is_asked_again_beside_a_new_task(plan_db):  # noqa: F811
    set_rules(plan_db[0], "demo", ("spec", "lead", None, None))
    write(plan_db, FIRST)
    decide(plan_db, "T-2", "approve", by="lead")
    decide(plan_db, "T-1", "reject", by="lead")
    assert status(plan_db, "T-2") == "spec"
    write(plan_db, again(NEW, third=True))
    assert "T-2" in str(changed_cards(plan_db))


def decided(db, card, action, who, previous=None):
    conn = db[0]
    if not conn.execute("SELECT 1 FROM approval WHERE id = ?", (card,)).fetchone():
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                     " created_at) VALUES ('demo', ?, ?, 'spec', 't', '{\"held_tasks\": [\"T-9\"]}', 'lead', 'lead',"
                     " 'open', 'now')", (card, card))
    audit.record(conn, "demo", f"{action} approval", "approval", card,
                 {"decider_kind": who, **({"previous_status": previous} if previous else {})},
                 actor_type="human", actor_id="po")


@pytest.mark.parametrize("decisions, by_person", [  # oldest decision first; the result is newest first
    ([("a", "rejected", "lead")], [False]),
    ([("a", "rejected", "lead"), ("b", "approved", "lead")], []),
    ([("a", "rejected", "human"), ("b", "approved", "lead")], [True]),
    ([("a", "rejected", "mcp"), ("b", "approved", "auto")], [True]),
    ([("a", "rejected", "human"), ("b", "approved", "human")], []),
    ([("a", "rejected", "lead"), ("b", "rejected", "human"), ("c", "approved", "lead")], [True]),
    ([("a", "rejected", "lead"), ("b", "approved", "auto"), ("b", "reversed", "auto", "approved")], [True, False]),
    ([("a", "rejected", "mcp"), ("a", "reversed", "mcp", "rejected")], []),
], ids=["agent-no", "agent-yes-ends-it", "lead-yes-leaves-persons", "auto-yes-leaves-persons", "persons-yes",
        "lead-yes-ends-only-agents", "reversed-yes", "overturned-no"])
def test_which_noes_stand(plan_db, decisions, by_person):  # noqa: F811
    for d in decisions:
        decided(plan_db, *d)
    assert [person for _, person in approvals.refusals(plan_db[0], "demo", "T-9")] == by_person


@pytest.mark.parametrize("gate", ["spec", "risky"])
def test_only_a_spec_card_is_marked_as_holding_a_refused_task(plan_db, gate):  # noqa: F811
    refuse(plan_db, "human")
    res = approvals.raise_gate(plan_db[0], EventBus(), "demo", gate, "Ask", task_id="T-1", role="planner",
                               payload={"person_refused": True} if gate == "risky" else {})
    assert ("person_refused" in res.approval["payload"]) == (gate == "spec")


def test_a_refused_task_that_can_no_longer_be_released_blocks_nobody(plan_db):  # noqa: F811
    older, newer = two_cards(plan_db)
    answer(plan_db, newer, "reject")
    for tid in ("T-1", "T-2"):
        set_status(plan_db, tid, "cancelled")
    answer(plan_db, older, "approve", by="lead")


def test_the_lead_cannot_approve_a_new_task_card_raised_before_the_persons_no(plan_db):  # noqa: F811
    set_rules(plan_db[0], "demo", ("spec", "lead", None, None))
    write(plan_db, FIRST)
    conn = plan_db[0]
    first = conn.execute("SELECT id FROM approval WHERE task_id = 'T-1'").fetchone()["id"]
    second = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve", task_id="T-1", role="planner")
    answer(plan_db, second.approval["id"], "reject")
    with pytest.raises(GateError):
        answer(plan_db, first, "approve", by="lead")
    conn.rollback()
    assert status(plan_db, "T-1") == "spec"


def test_reversing_a_changed_card_takes_back_each_task_it_released(plan_db):  # noqa: F811
    older, newer = two_cards(plan_db)
    answer(plan_db, newer, "approve", by="lead")
    assert status(plan_db, "T-1") == status(plan_db, "T-2") == "ready"
    approvals.reverse(plan_db[0], EventBus(), "demo", newer, decider_id="po")
    assert status(plan_db, "T-1") == status(plan_db, "T-2") == "spec"


@pytest.mark.parametrize("by, says", [("lead", True), ("mcp", False)])
def test_the_refusal_tells_the_lead_to_pass_the_card_on(plan_db, by, says):  # noqa: F811
    older, newer = two_cards(plan_db)
    answer(plan_db, newer, "reject")
    with pytest.raises(GateError) as refused:
        answer(plan_db, older, "approve", by=by)
    plan_db[0].rollback()
    assert ("moshpit_escalate" in refused.value.message) == says
