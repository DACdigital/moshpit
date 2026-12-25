"""More checks: the lead path, a gate approved at once by policy, a failed write, and a hand-written entry.

Each test checks the text of the decisions.md entry. The audit row is checked where the actor matters.
"""

import json
import sqlite3
from functools import partial

import pytest

from moshpit.flow import po
from moshpit.gates import approvals
from tests.conftest import run_git
from tests.test_exception_decisions import citing, entry, env, field, raise_gate, text  # noqa: F401 (env is a fixture)

OUTSIDE = {"branch": "feat/widget", "outside_owns": ["src/shared/util.py"]}


def audit_approver(f, did: str) -> str:
    """Who approved the entry moshpit wrote."""
    rows = f.sql("SELECT actor_type, detail FROM audit_event WHERE action = 'recorded decision' AND object_id = ?", did)
    assert len(rows) == 1 and rows[0]["actor_type"] == "moshpit", rows
    return json.loads(rows[0]["detail"])["approved_by"]["kind"]


def set_policy(f, *, autonomy="supervised", merge_mode=None):
    with f.c.app.state.flow.conn() as c:
        if merge_mode:
            # The template already has a merge rule at level 4 (human); on a tie the stricter mode wins, so change it.
            c.execute("UPDATE gate_rule SET mode = ? WHERE project_id = 'demo' AND gate = 'merge' AND role_id IS NULL"
                      " AND action_pattern IS NULL", (merge_mode,))
        c.execute("UPDATE project SET autonomy = ? WHERE id = 'demo'", (autonomy,))
        c.commit()


def test_lead_path_is_written_as_the_lead_by_gate_policy(env):
    f = env
    set_policy(f, autonomy="autonomous")
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    gate = f.c.app.state.gate_client
    done = f.c.portal.call(partial(gate.decide, a["id"], "approve", "small and safe", "A-01", project_id="demo"))
    assert done["status"] == "approved" and done["decider_kind"] == "lead"
    did = done["effects"]["exception_decision"]
    assert did == "D-3"
    e = entry(f, did)
    assert e[0] == f"### D-3: Exception (scope) at merge gate {a['id']}: Merge feat/widget: list widgets"
    assert field(e, "Answered by").startswith("lead (autonomous), ")
    assert field(e, "Authority") == "lead mode by gate policy"
    assert field(e, "Approval") == a["id"]
    assert audit_approver(f, did) == "lead"


def test_policy_auto_does_not_approve_files_outside_owns_so_the_record_names_who_did(env):
    f = env
    set_policy(f, merge_mode="auto")
    flow = f.c.app.state.flow
    with flow.conn() as c:  # the way the flow raises its merge gate (request_merge)
        r = flow._raise_gate(c, "demo", "merge", "Merge feat/widget: list widgets", payload=OUTSIDE)
    a = r["approval"]
    assert a["status"] == "open" and a["mode"] == "human" and not citing(f, a["id"])
    did = f.ok(f.decide(a["id"]))["effects"]["exception_decision"]
    e = entry(f, did)
    assert field(e, "Answered by").startswith("human, ") and field(e, "Authority") == "product owner"
    assert audit_approver(f, did) == "person"


def decided_events(f, monkeypatch) -> list[tuple[int, str | None]]:
    """Per "decided" event: how many decisions of the approval are recorded, and the warning the event carries."""
    bus, seen = f.c.app.state.bus, []
    real = bus.publish

    def publish(event):
        if event.get("kind") == "approval" and event.get("event") == "decided":
            done = [d for d in po.list_decisions(f.repo) if d["approval_id"] == event["approval_id"]]
            seen.append((len(done), event["approval"].get("decision_warning")))
        real(event)

    monkeypatch.setattr(bus, "publish", publish)
    return seen


def test_a_gate_approved_at_once_is_announced_after_its_effects(env, monkeypatch):
    f = env
    set_policy(f, merge_mode="auto")
    seen = decided_events(f, monkeypatch)
    flow = f.c.app.state.flow
    effects = flow.after_decision

    def noted(*args):
        seen.append("effects")
        return effects(*args)

    monkeypatch.setattr(flow, "after_decision", noted)
    with flow.conn() as c:  # no files outside owns: `auto` approves at once, as before
        r = flow._raise_gate(c, "demo", "merge", "Merge feat/widget: list widgets", payload={"branch": "feat/widget"})
    assert r["approval"]["decider_kind"] == "auto"
    assert seen == ["effects", (0, None)]


@pytest.mark.parametrize("readable", [True, False])
def test_the_decided_event_shows_the_step_that_failed_when_it_can_be_read(env, monkeypatch, readable):
    f = env

    def boom(*args, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(po, "add", boom)
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    seen = decided_events(f, monkeypatch)
    if not readable:  # the database cannot be read after the effects: the event still goes out, with the earlier read
        flow = f.c.app.state.flow
        effects = flow.after_decision

        def locked(*args):
            raise sqlite3.OperationalError("database is locked")

        def then_locked(c, a):
            effects(c, a)
            monkeypatch.setattr(approvals, "get", locked)

        monkeypatch.setattr(flow, "after_decision", then_locked)
    f.ok(f.decide(a["id"]))
    assert len(seen) == 1 and bool(seen[0][1]) is readable


def test_a_failed_write_still_returns_the_decision(env, monkeypatch):
    f = env

    def boom(*args, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(po, "add", boom)
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    done = f.ok(f.decide(a["id"]))
    assert done["status"] == "approved"
    assert done["effects"]["exception_decision_error"].startswith("approved, but the exception decision was not saved: OSError")
    assert "disk full" not in str(done)  # the raw message may hold a path: the reply has the type only
    assert "exception_decision" not in done["effects"]
    assert citing(f, a["id"]) == []
    assert "### D-3: " not in text(f)


def test_a_hand_written_entry_citing_the_approval_does_not_block_the_real_one(env):
    f = env
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    hand = (f"### D-3: Exception (scope) at merge gate {a['id']}: written by hand\n- Answer: Approved\n"
            f"- Kind: exception\n- Exception: scope\n- Approval: {a['id']}\n- Answered by: human, 2026-12-02T10:00:00+00:00\n\n")
    (f.repo / ".moshpit" / "decisions.md").write_text(text(f).replace("### D-2: ", hand + "### D-2: ", 1))
    run_git(f.repo, "add", ".moshpit/decisions.md")
    run_git(f.repo, "commit", "-q", "-m", "a hand-written entry")
    done = f.ok(f.decide(a["id"]))
    assert done["effects"]["exception_decision"] == "D-4"
    e = entry(f, "D-4")
    assert e[0] == f"### D-4: Exception (scope) at merge gate {a['id']}: Merge feat/widget: list widgets"
    assert field(e, "Authority") == "product owner"
    assert audit_approver(f, "D-4") == "person"
