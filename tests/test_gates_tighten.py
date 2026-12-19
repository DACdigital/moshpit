"""Rules from an uncommitted gates.yaml may only make gates stricter.

When main has never committed gates.yaml, the working-tree copy can be written by an agent, so it is read
only for the rules that tighten: per field the stricter value is applied, a looser one is ignored, and where
there is no clear order the default wins. The field order: modes deny > human > lead > reviewer > auto
(gates.engine.STRICTNESS, docs/spec/data-model.md); caps lower is stricter; an action pattern is judged against
the mode that applies to it without the uncommitted rule. deny outside the risky gate, reviewer without a
reviewer_role and an unknown role never pass validation, so they are never taken. The note for the state lists
the applied rules.
"""

import json

from moshpit.api import project_detail as _project_detail
from moshpit.loader import GateDef, GatesFile, merge_tighter
from moshpit.sync import NOT_COMMITTED_NOTE, sync_project
from moshpit.template import write_template

GATES = ".moshpit/gates.yaml"

TIGHT = """autonomy: supervised
lead_role: lead
default: human
gates:
  budget: { mode: auto, cap: { usd_per_task: 5 } }
  merge: { mode: human }
  risky:
    default: human
    actions:
      "Bash(git push*)": deny
      "WebFetch": auto
"""

LOOSE = """autonomy: autonomous
lead_role: reviewer
default: auto
gates:
  merge: { mode: auto }
  risky:
    default: auto
    actions:
      "WebFetch": auto
"""


def merged(base: GatesFile, over: GatesFile, roles=("lead",)) -> tuple[GatesFile, list[str]]:
    return merge_tighter(base, over, set(roles))


def detail(conn, pid="demo"):
    return _project_detail(conn, pid, None)  # no data dir: no seat files to read


# caps --------------------------------------------------------------------------------------------


def test_a_lower_cap_is_applied_and_a_higher_one_is_ignored():
    base = GatesFile(gates={"budget": GateDef(mode="human", cap={"usd_per_task": 20})})
    out, applied = merged(base, GatesFile(gates={"budget": GateDef(cap={"usd_per_task": 5})}))
    assert out.gates["budget"].cap == {"usd_per_task": 5}
    assert applied == ["budget: 1 cap"]
    out, applied = merged(base, GatesFile(gates={"budget": GateDef(cap={"usd_per_task": 50})}))
    assert out.gates["budget"].cap == {"usd_per_task": 20}
    assert applied == []  # a higher cap is looser: the default stands
    out, applied = merged(base, GatesFile(gates={"budget": GateDef(cap={"gpu_hours_per_task": 8})}))
    assert out.gates["budget"].cap == {"usd_per_task": 20, "gpu_hours_per_task": 8}
    assert applied == ["budget: 1 cap"]


def test_a_cap_key_the_default_does_not_have_is_applied():
    out, applied = merged(GatesFile(), GatesFile(gates={"budget": GateDef(cap={"usd_per_task": 5})}))
    assert out.gates["budget"].cap == {"usd_per_task": 5}
    assert out.gates["budget"].mode is None
    assert applied == ["budget: 1 cap"]


# allowed deciders ----------------------------------------------------------------------------------


def test_a_stricter_decider_is_applied_and_a_looser_one_is_ignored():
    base = GatesFile(gates={"merge": GateDef(mode="auto")})
    out, applied = merged(base, GatesFile(gates={"merge": GateDef(mode="human")}))
    assert out.gates["merge"].mode == "human"
    assert applied == ["merge: mode"]
    out, applied = merged(base, GatesFile(gates={"merge": GateDef(mode="auto")}))
    assert out.gates["merge"].mode == "auto"
    assert applied == []  # a tie keeps the base
    out, applied = merged(GatesFile(), GatesFile(gates={"merge": GateDef(mode="lead")}))
    assert "merge" not in out.gates  # the default human is stricter than lead: nothing taken
    assert applied == []


def test_deny_outside_risky_and_reviewer_without_a_role_are_never_taken():
    base = GatesFile(gates={"merge": GateDef(mode="auto")})
    out, applied = merged(base, GatesFile(gates={"merge": GateDef(mode="deny")}))
    assert out.gates["merge"].mode == "auto" and applied == []
    out, applied = merged(base, GatesFile(gates={"merge": GateDef(mode="reviewer")}))
    assert out.gates["merge"].mode == "auto" and applied == []
    out, applied = merged(base, GatesFile(gates={"merge": GateDef(mode="reviewer", reviewer_role="qa")}))
    assert out.gates["merge"].mode == "reviewer" and out.gates["merge"].reviewer_role == "qa"
    assert applied == ["merge: mode"]


# human-needed action patterns and never-delegable ones ---------------------------------------------


def test_a_human_needed_action_is_applied_and_an_auto_one_is_ignored():
    base = GatesFile(gates={"risky": GateDef(default="auto")})
    out, applied = merged(base, GatesFile(gates={"risky": GateDef(
        default="auto", actions={"Bash(x*)": "human"})}))
    assert out.gates["risky"].actions == {"Bash(x*)": "human"}
    assert applied == ["risky: 1 action rule"]
    base = GatesFile(gates={"risky": GateDef(default="human")})
    out, applied = merged(base, GatesFile(gates={"risky": GateDef(
        default="human", actions={"Bash(y*)": "auto", "Bash(z*)": "human", "WebFetch": "reviewer"})}))
    assert out.gates["risky"].actions == {}
    assert applied == []  # auto is looser, human ties the default, reviewer never applies to an action


def test_deny_patterns_accumulate_as_a_superset():
    base = GatesFile(gates={"risky": GateDef(default="human", actions={"Bash(a*)": "deny"})})
    out, applied = merged(base, GatesFile(gates={"risky": GateDef(default="human", actions={
        "Bash(a*)": "deny", "Bash(b*)": "deny"})}))
    assert out.gates["risky"].actions == {"Bash(a*)": "deny", "Bash(b*)": "deny"}
    assert applied == ["risky: 1 deny pattern"]  # only the new pattern is counted
    out, applied = merged(GatesFile(), GatesFile(
        gates={"risky": GateDef(actions={"Bash(rm -rf*)": "deny"})}))
    assert out.gates["risky"].actions == {"Bash(rm -rf*)": "deny"}
    assert out.gates["risky"].default is None
    assert applied == ["risky: 1 deny pattern"]


# no clear order: the default wins --------------------------------------------------------------------


def test_ties_and_unordered_fields_keep_the_default():
    out, applied = merged(GatesFile(), GatesFile(
        autonomy="autonomous", lead_role="reviewer", default="auto",
        gates={"merge": GateDef(mode="auto")}))
    assert (out.autonomy, out.lead_role, out.default) == ("supervised", "lead", "human")
    assert applied == [] and "merge" not in out.gates  # lead_role is not a strictness field either
    out, applied = merged(GatesFile(autonomy="autonomous"), GatesFile(autonomy="supervised"))
    assert out.autonomy == "supervised" and applied == ["project: autonomy"]
    out, applied = merged(GatesFile(default="auto"), GatesFile(default="human"))
    assert out.default == "human" and applied == ["project: default"]


def test_role_overrides_are_judged_against_the_rule_that_applies_without_them():
    base = GatesFile(roles={"lead": {"spec": GateDef(mode="auto")}})
    out, applied = merged(base, GatesFile(roles={"lead": {"spec": GateDef(mode="human")}}))
    assert out.roles["lead"]["spec"].mode == "human"
    assert applied == ["role lead spec: mode"]
    out, _ = merged(base, GatesFile(roles={"lead": {"spec": GateDef(mode="reviewer", reviewer_role="qa")}}))
    assert out.roles["lead"]["spec"].mode == "reviewer"  # reviewer is stricter than auto
    out, applied = merged(GatesFile(roles={"lead": {"spec": GateDef(mode="human")}}),
                          GatesFile(roles={"lead": {"spec": GateDef(mode="auto")}}))
    assert out.roles["lead"]["spec"].mode == "human" and applied == []
    out, applied = merged(GatesFile(), GatesFile(roles={"ghost": {"merge": GateDef(mode="deny")}}))
    assert out.roles == {} and applied == []  # an unknown role in the untrusted file is never taken
    out, applied = merged(GatesFile(), GatesFile(roles={"lead": {"merge": GateDef(mode="auto")}}))
    assert out.roles == {} and applied == []


def test_the_applied_list_is_capped_and_counts_patterns_instead_of_listing_them():
    actions = {f"Bash(cmd{i:02d}*)": "deny" for i in range(25)}
    out, applied = merged(GatesFile(), GatesFile(gates={"risky": GateDef(actions=actions)}))
    assert len(out.gates["risky"].actions) == 25  # every one is taken
    assert applied == ["risky: 25 deny patterns"]  # the note counts them, it does not list them
    roles = [f"r{i:02d}" for i in range(30)]
    over = GatesFile(roles={r: {"merge": GateDef(mode="human")} for r in roles})
    _, applied = merge_tighter(GatesFile(gates={"merge": GateDef(mode="auto")}), over, set(roles))
    assert len(applied) == 21 and applied[-1] == "+10 more"


# the never-committed state end to end ----------------------------------------------------------------


def test_never_committed_stricter_rules_are_applied_and_the_note_lists_them(conn, repo):
    write_template(repo, "Demo", commit=False)
    (repo / GATES).write_text(TIGHT)
    sync_project(conn, repo)
    row = conn.execute("SELECT autonomy, lead_role, default_gate_mode, budget_cap FROM project").fetchone()
    assert tuple(row[:3]) == ("supervised", "lead", "human")  # the loosened parts are ignored
    assert json.loads(row[3]) == {"usd_per_task": 5}
    rules = [tuple(r) for r in conn.execute(
        "SELECT gate, role_id, action_pattern, mode, level FROM gate_rule").fetchall()]
    assert rules == [("risky", None, "Bash(git push*)", "deny", 2)]
    note = detail(conn)["gates_uncommitted"]
    assert note.startswith("gates.yaml is not committed on main")
    assert "budget: 1 cap" in note
    assert "risky: 1 deny pattern" in note
    assert "git push" not in note  # the pattern itself is file text: never shown
    assert "WebFetch" not in note  # the ignored rule is not listed
    audit = json.loads(conn.execute(
        "SELECT detail FROM audit_event WHERE action = 'gates not committed'").fetchone()["detail"])
    assert audit["note"] == note  # the page note and the audit note are the same note


def test_never_committed_loosening_only_file_keeps_the_defaults_and_the_plain_note(conn, repo):
    write_template(repo, "Demo", commit=False)
    (repo / GATES).write_text(LOOSE)
    sync_project(conn, repo)
    row = conn.execute("SELECT autonomy, lead_role, default_gate_mode, budget_cap FROM project").fetchone()
    assert tuple(row) == ("supervised", "lead", "human", None)
    assert conn.execute("SELECT COUNT(*) FROM gate_rule").fetchone()[0] == 0
    assert detail(conn)["gates_uncommitted"] == NOT_COMMITTED_NOTE
    audit = json.loads(conn.execute(
        "SELECT detail FROM audit_event WHERE action = 'gates not committed'").fetchone()["detail"])
    assert audit["note"] == NOT_COMMITTED_NOTE


def test_never_committed_unreadable_gates_yaml_falls_back_to_the_defaults(conn, repo):
    write_template(repo, "Demo", commit=False)
    (repo / GATES).write_text("autonomy: [unclosed\n")
    sync_project(conn, repo)  # an invalid uncommitted file must not break the load
    assert conn.execute("SELECT autonomy, lead_role FROM project").fetchone()[:] == ("supervised", "lead")
    assert conn.execute("SELECT COUNT(*) FROM gate_rule").fetchone()[0] == 0
    assert detail(conn)["gates_uncommitted"] == NOT_COMMITTED_NOTE