"""What a replan does to a task it keeps: which get the new words, and which get a card again."""

import contextlib
import copy
from types import SimpleNamespace

import pytest

from moshpit.events import EventBus
from moshpit.flow import plan
from moshpit.flow.service import FlowService
from moshpit.gates import approvals
from tests.test_approvals import set_rules
from tests.test_flow import plan_db  # noqa: F401  (fixture)


def task(title, covers, **more):
    return {"title": title, "owns": [f"{title}.py"], "description": f"Old {title}.", "covers": covers, **more}


def roadmap(spec, *tasks):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": "R-1", "title": "Add", "spec": spec, "tasks": list(tasks)}]}]}


OLD, NEW = "1. add works.\n2. help lists add.", "1. add works.\n2. help lists add first."
FIRST = roadmap(OLD, task("a", "1"), task("b", "2"))


def write(db, doc):
    conn, project = db
    plan.write_plan(conn, EventBus(), project, copy.deepcopy(doc), agent_id=None)


def decide(db, task_id, outcome):
    conn, _ = db
    card = conn.execute("SELECT id FROM approval WHERE task_id = ? AND status = 'open'", (task_id,)).fetchone()
    approvals.decide(conn, EventBus(), "demo", card["id"], outcome, decider_kind="human", decider_id="po", note="n")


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
    (OLD, ["T-1", "T-3"], ["spec", "ready", "spec"]),  # only the sent back one has no card left
], ids=["spec-changed", "spec-unchanged"])
def test_which_older_task_gets_a_card_beside_a_new_task(plan_db, spec, cards, states):  # noqa: F811
    write(plan_db, FIRST)
    decide(plan_db, "T-1", "reject")
    decide(plan_db, "T-2", "approve")
    write(plan_db, again(spec, third=True))
    assert open_cards(plan_db) == cards
    assert [tasks_of(plan_db)[t][0] for t in ("T-1", "T-2", "T-3")] == states


def test_a_task_with_an_open_card_gets_no_second_one(plan_db):  # noqa: F811
    write(plan_db, FIRST)
    write(plan_db, again(OLD, third=True))
    assert open_cards(plan_db) == ["T-1", "T-2", "T-3"]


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
    write(plan_db, again(NEW, third=True))
    held = conn.execute("SELECT json_extract(payload, '$.held_tasks') FROM approval WHERE status = 'open'"
                        " AND json_extract(payload, '$.changed')").fetchone()
    assert held and held[0] == '["T-2"]'


def left(db):
    """T-1 sent back, then a later card of the item approved the spec and released nothing."""
    write(db, FIRST)
    decide(db, "T-1", "reject")
    conn = db[0]
    approvals.raise_gate(conn, EventBus(), "demo", "spec", "Later", role="planner",
                         payload={"item_id": "R-1", "changed": True, "held_tasks": []})
    card = conn.execute("SELECT id FROM approval WHERE title = 'Later'").fetchone()
    approvals.decide(conn, EventBus(), "demo", card["id"], "approve", decider_kind="human", decider_id="po")


@pytest.mark.parametrize("change, cards", [
    ("SELECT 1", ["T-1", "T-2"]),
    ("DELETE FROM approval WHERE task_id = 'T-2'", ["T-1"]),              # no card was ever decided: not this case
    ("UPDATE spec SET status = 'draft'", ["T-2"]),                        # the planner has it again
    ("UPDATE approval SET status = 'rejected' WHERE title = 'Later'", ["T-2"]),
    ("UPDATE approval SET payload = '{\"item_id\": \"R-9\"}' WHERE title = 'Later'", ["T-2"]),
], ids=["left", "no-card", "spec-draft", "later-card-not-approved", "later-card-of-another-item"])
def test_a_task_left_in_spec_gets_one_card(plan_db, change, cards):  # noqa: F811
    left(plan_db)
    plan_db[0].execute(change)
    plan_db[0].commit()
    for _ in range(2):  # the second look adds nothing
        plan.ask_for_left_specs(plan_db[0], EventBus(), "demo")
    assert open_cards(plan_db) == cards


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
    assert open_cards(plan_db) == ["T-1", "T-2"] and "half done" not in tasks_of(plan_db)["T-1"][1]
