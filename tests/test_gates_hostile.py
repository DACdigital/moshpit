"""An uncommitted gates.yaml is untrusted: whatever it holds, sync never fails because of it, the default rules
stay, and the note and the audit row describe exactly the file text and the rule set the loader used, in counts
and gate names only (never text from the file)."""

import hashlib
import json
import os
import random

import pytest
import yaml

from moshpit import loader
from moshpit.api import project_detail
from moshpit.gates.engine import STRICTNESS, decide_mode, load_policy
from moshpit.sync import NOT_COMMITTED_NOTE, sync_project
from moshpit.template import write_template

GATES = ".moshpit/gates.yaml"
DENY = {"gates": {"risky": {"actions": {"Bash(x*)": "deny"}}}}  # a rule that would apply if the file were taken


def dump(doc) -> str:
    return yaml.safe_dump(doc, allow_unicode=True)


def _plain(repo, text: str):
    (repo / GATES).write_text(text)


def _replace(repo, make):
    """Take the template's gates.yaml away and put `make(path)` in its place."""
    f = repo / GATES
    f.unlink()
    make(f)


def _symlink(repo):
    target = repo.parent / (repo.name + "-secret.yaml")
    target.write_text(dump(DENY))
    _replace(repo, lambda f: f.symlink_to(target))


# one row per hostile input: how the file is written. Every row would tighten a rule if it were taken.
HOSTILE = {
    "non-string key": lambda r: _plain(r, "1: x\n" + dump(DENY)),
    "non-string nested key": lambda r: _plain(r, dump({"gates": {1: {"mode": "human"}, "risky": {"actions": {"Bash(x*)": "deny"}}}})),
    "3000-deep nesting": lambda r: _plain(r, "a: " + "[" * 3000 + "]" * 3000 + "\n" + dump(DENY)),
    "oversize file": lambda r: _plain(r, dump(DENY) + "# " + "x" * loader.GATES_MAX_BYTES + "\n"),
    "gate name in the wrong case": lambda r: _plain(r, dump({"gates": {"Risky": {"actions": {"Bash(x*)": "deny"}}}})),
    "duplicate key": lambda r: _plain(r, "default: human\ndefault: auto\n" + dump({"gates": {"merge": {"mode": "auto"}}})),
    "alias": lambda r: _plain(r, "default: &d auto\ngates:\n  merge: {mode: *d}\n  risky: {default: *d}\n"),
    "bool for a string": lambda r: _plain(r, "lead_role: true\n" + dump(DENY)),
    "list for a map": lambda r: _plain(r, "gates:\n  - risky\n"),
    "nan cap": lambda r: _plain(r, "gates:\n  budget: {cap: {usd_per_task: .nan}}\n"),
    "inf cap": lambda r: _plain(r, "gates:\n  budget: {cap: {usd_per_task: .inf}}\n"),
    "negative inf cap": lambda r: _plain(r, "gates:\n  budget: {cap: {usd_per_task: -.inf}}\n"),
    "not a mapping": lambda r: _plain(r, "- a\n- b\n"),
    "binary bytes": lambda r: (r / GATES).write_bytes(b"\xff\xfe\x00" + dump(DENY).encode()),
    "symlink": _symlink,
    "fifo": lambda r: _replace(r, lambda f: os.mkfifo(f)),
    "directory": lambda r: _replace(r, lambda f: f.mkdir()),
}


def _state(conn):
    proj = tuple(conn.execute("SELECT autonomy, lead_role, default_gate_mode, budget_cap FROM project").fetchone())
    rules = [tuple(r) for r in conn.execute("SELECT gate, role_id, action_pattern, mode FROM gate_rule").fetchall()]
    return proj, rules


@pytest.mark.parametrize("name", HOSTILE)
def test_a_hostile_uncommitted_file_is_ignored_and_the_defaults_stay(conn, repo, name):
    write_template(repo, "Demo", commit=False)
    HOSTILE[name](repo)
    sync_project(conn, repo)  # never raises
    assert _state(conn) == (("supervised", "lead", "human", None), [])
    assert project_detail(conn, "demo", None)["gates_uncommitted"] == NOT_COMMITTED_NOTE


def test_the_table_can_tell_a_taken_file_from_an_ignored_one(conn, repo):
    write_template(repo, "Demo", commit=False)
    _plain(repo, dump(DENY))
    sync_project(conn, repo)
    assert _state(conn)[1] == [("risky", None, "Bash(x*)", "deny")]


def test_the_size_cap_is_a_named_limit_and_a_file_at_the_limit_is_read(conn, repo):
    write_template(repo, "Demo", commit=False)
    head = dump(DENY)
    _plain(repo, head + "#" * (loader.GATES_MAX_BYTES - len(head) - 1) + "\n")
    assert (repo / GATES).stat().st_size == loader.GATES_MAX_BYTES
    sync_project(conn, repo)
    assert _state(conn)[1] == [("risky", None, "Bash(x*)", "deny")]


# the note is built from what the loader read and applied ---------------------------------------------------


def _audit(conn):
    return [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM audit_event WHERE action = 'gates not committed' ORDER BY rowid")]


def test_a_file_rewritten_between_reads_cannot_split_the_note_from_the_rules(conn, repo, monkeypatch):
    write_template(repo, "Demo", commit=False)
    first = dump(DENY)
    _plain(repo, first)
    real, reads = loader.read_text_safe, []

    def reading(path, **kw):
        text = real(path, **kw)
        if path.name == "gates.yaml":
            reads.append(text)
            path.write_text(dump({"gates": {"merge": {"mode": "auto"}}}))  # an agent rewrites the file after the read
        return text

    monkeypatch.setattr(loader, "read_text_safe", reading)
    sync_project(conn, repo)
    assert _state(conn)[1] == [("risky", None, "Bash(x*)", "deny")]
    row = _audit(conn)[-1]
    assert row["sha256"] == hashlib.sha256(first.encode()).hexdigest()  # the digest of the text the rules came from
    assert row["note"] == project_detail(conn, "demo", None)["gates_uncommitted"]
    assert "risky: 1 deny pattern" in row["note"]


ROLE_GATES = {"roles": {"extra": {"merge": {"mode": "human"}, "budget": {"cap": {"usd_per_task": 1}}}}}


def test_a_role_added_or_removed_with_the_same_gates_yaml_updates_the_note(conn, repo):
    write_template(repo, "Demo", commit=False)
    _plain(repo, dump(ROLE_GATES))
    role = repo / ".moshpit" / "roles" / "extra.md"

    def note():
        sync_project(conn, repo)
        return project_detail(conn, "demo", None)["gates_uncommitted"]

    assert note() == NOT_COMMITTED_NOTE  # no role "extra" yet: its rules are not taken
    role.write_text((repo / ".moshpit/roles/qa.md").read_text().replace("id: qa", "id: extra", 1))
    assert "role extra budget: 1 cap" in note()
    role.unlink()
    assert note() == NOT_COMMITTED_NOTE
    assert len(_audit(conn)) == 3  # one row per change of the applied set, the file text never changed


HOSTILE_PATTERN = "Bash(evil\n\u202egnp.exe /etc/passwd \u2066*)"
HOSTILE_CAP = "usd\u202e_per\ntask /etc/shadow"


def test_text_from_the_file_never_reaches_the_note_or_the_audit_row(conn, repo):
    write_template(repo, "Demo", commit=False)
    _plain(repo, dump({"gates": {"risky": {"actions": {HOSTILE_PATTERN: "deny"}},
                                 "budget": {"cap": {HOSTILE_CAP: 1}}}}))
    sync_project(conn, repo)
    assert _state(conn)[1] == [("risky", None, HOSTILE_PATTERN, "deny")]  # the rule is applied
    note = project_detail(conn, "demo", None)["gates_uncommitted"]
    assert "risky: 1 deny pattern" in note and "budget: 1 cap" in note
    seen = note + json.dumps(_audit(conn), ensure_ascii=False) + "".join(
        r["detail"] or "" for r in conn.execute("SELECT detail FROM audit_event").fetchall())
    for bad in ("evil", "gnp", "/etc/", "shadow", "usd", "\u202e", "\u2066", "\\u202e"):
        assert bad not in seen, bad
    assert "\n" not in note


# decide_mode after the merge is never looser than the defaults ---------------------------------------------

GATE_NAMES = ["phase", "spec", "risky", "merge", "budget", "stuck", "role", "question", "proposal", "dependency"]
MODES = ["human", "lead", "reviewer", "auto", "deny"]
PATTERNS = ["Bash(rm -rf*)", "Bash(git push*)", "Bash(ls*)", "WebFetch", "Write(*)", "Bash(rm -rf /)"]
ACTIONS = [None, "Bash(rm -rf /tmp/x)", "Bash(git push origin main)", "Bash(ls -la)", "WebFetch", "Write(a.txt)"]
ROLES = [None, "lead", "qa", "ghost"]
CAP_VALUES = [0, 1, 5, 20, 1000, float("nan"), float("inf")]


def _random_gate(rng):
    d = {}
    if rng.random() < 0.7:
        d["mode"] = rng.choice(MODES)
    if rng.random() < 0.3:
        d["default"] = rng.choice(MODES)
    if rng.random() < 0.3:
        d["reviewer_role"] = rng.choice(["qa", "lead"])
    if rng.random() < 0.4:
        d["cap"] = {rng.choice(["usd_per_task", "gpu_hours_per_task"]): rng.choice(CAP_VALUES)}
    if rng.random() < 0.5:
        d["actions"] = {rng.choice(PATTERNS): rng.choice(MODES) for _ in range(rng.randint(1, 3))}
    return d


def _random_doc(rng):
    doc = {}
    if rng.random() < 0.4:
        doc["autonomy"] = rng.choice(["supervised", "autonomous"])
    if rng.random() < 0.4:
        doc["default"] = rng.choice(MODES)
    if rng.random() < 0.3:
        doc["lead_role"] = rng.choice(["lead", "qa", "reviewer"])
    doc["gates"] = {g: _random_gate(rng) for g in rng.sample(GATE_NAMES, rng.randint(0, 5))}
    for g in ("risky", "budget"):  # the two gates where a file can tighten a default that is already human
        if rng.random() < 0.5:
            doc["gates"][g] = _random_gate(rng)
    if rng.random() < 0.6:
        doc["roles"] = {r: {g: _random_gate(rng) for g in rng.sample(GATE_NAMES, rng.randint(1, 3))}
                        for r in rng.sample(["lead", "qa", "ghost"], rng.randint(1, 2))}
    return doc


def _policy(conn):
    policy, autonomy = load_policy(conn, "demo")
    return policy, autonomy


def test_decide_mode_after_the_merge_is_never_looser_than_the_defaults(conn, repo):
    write_template(repo, "Demo", commit=False)
    (repo / GATES).unlink()
    sync_project(conn, repo)  # no file: the production defaults
    base, base_autonomy = _policy(conn)
    rng, taken = random.Random(177), 0
    for _ in range(100):
        _plain(repo, dump(_random_doc(rng)))
        sync_project(conn, repo)  # never raises, whatever the file holds
        taken += bool(conn.execute("SELECT 1 FROM gate_rule UNION SELECT 1 FROM project WHERE budget_cap").fetchall())
        policy, autonomy = _policy(conn)
        assert autonomy == base_autonomy == "supervised"  # the production base is the strictest autonomy
        for gate in GATE_NAMES:
            for role in ROLES:
                for action in ACTIONS:
                    for amount in (None, {"usd_per_task": 500}):
                        for mode in ("supervised", "autonomous"):
                            was = decide_mode(base, gate, role=role, action=action, autonomy=mode, amount=amount)
                            now = decide_mode(policy, gate, role=role, action=action, autonomy=mode, amount=amount)
                            assert STRICTNESS[now.mode] >= STRICTNESS[was.mode], (gate, role, action, mode, was, now)
    assert taken > 10  # the generator does produce files that tighten something
