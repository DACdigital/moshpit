"""A merge that can change what the agents are told or may run needs a person: everything under .moshpit/ but a few named
records, and mcp.json in any folder. Real repositories; the commits are the ones a merge would take.
The rule is in moshpit.flow.merge_guard, the check at the merge in moshpit.flow.merge."""

from pathlib import Path

import pytest

import moshpit
from moshpit import db
from moshpit.flow import merge_guard
from moshpit.gates import approvals
from moshpit.gates.approvals import human_only
from moshpit.gates.errors import GateError
from moshpit.prompt_edit import save_prompt, view
from tests.flow_env import GOOD_ADD, commit_in
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_gates_changed import _raw_merge_gate, _to_merge_request
from tests.test_merge_guard import FILE, LINK, SUBMODULE, Case, commit

PROJECT, ROLE, AGENT, RULE = (f".moshpit/{p}" for p in
                              ("project.yaml", "roles/backend-dev.md", "agents/A-01.md", "rules/process.md"))
MAIN = {PROJECT: (FILE, "id: demo\n"), ROLE: (FILE, "role\n" * 20), AGENT: (FILE, "agent\n"), RULE: (FILE, "rule\n"),
        ".moshpit/design/accepted": (FILE, "1\n"), "tools/mcp.json": (FILE, "{}\n"), "a.py": (FILE, "x = 1\n")}


def changed(repo, branch, *, main=None, main_later=None):
    """What a merge of a branch with these entries changes that only a person may approve."""
    fork = commit(repo, "refs/heads/main", "HEAD", MAIN | (main or {}))
    head = commit(repo, "refs/heads/task/T-1", fork, branch)
    now = commit(repo, "refs/heads/main", fork, main_later) if main_later else fork
    return merge_guard.config_changes(repo, now, merge_guard.preview(repo, now, head).changes)


# moshpit reads these from main into a prompt, or tells an agent to work from them
IN_PROMPTS = [f".moshpit/{p}" for p in (
    "decisions.md", "design/v1/home.html", "design/v1/screens.yaml", "discovery/architecture.md", "discovery/brief.md",
    "discovery/challenge.md", "discovery/estimate.yaml", "discovery/material/a.txt", "discovery/sources/S-001.md",
    "roadmap.yaml", "scenarios/R-1.md", "specs/R-1.md")]

# written here and not taken from the source: a new exception needs a decision
RECORDS = [f".moshpit/{p}" for p in ("design/accepted", "discovery/roadmap-draft.yaml", "discovery/verdict.md")]

NEEDS_A_PERSON = {
    "the project file": ({PROJECT: (FILE, "id: other\n")}, [PROJECT]),
    "a role": ({ROLE: (FILE, "new\n")}, [ROLE]),
    "a new role": ({".moshpit/roles/new.md": (FILE, "new\n")}, [".moshpit/roles/new.md"]),
    "a file in a subfolder of the roles": ({".moshpit/roles/sub/x.md": (FILE, "x\n")}, [".moshpit/roles/sub/x.md"]),
    "an agent": ({AGENT: (FILE, "new\n")}, [AGENT]),
    "a rule set": ({RULE: (FILE, "new\n")}, [RULE]),
    "mcp.json at the top": ({"mcp.json": (FILE, "{}\n")}, ["mcp.json"]),
    ".mcp.json at the top": ({".mcp.json": (FILE, "{}\n")}, [".mcp.json"]),
    "mcp.json in a folder": ({"tools/mcp.json": (FILE, "[]\n")}, ["tools/mcp.json"]),
    "a role in other letters": ({".moshpit/Roles/Lead.MD": (FILE, "x\n")}, [".moshpit/Roles/Lead.MD"]),
    "mcp.json in other letters": ({"web/.MCP.json": (FILE, "{}\n")}, ["web/.MCP.json"]),
    "a deleted role": ({ROLE: None}, [ROLE]),
    "a role renamed away": ({ROLE: None, "old.md": MAIN[ROLE]}, [ROLE]),
    "a file renamed to a role": ({"a.py": None, ".moshpit/roles/a.md": MAIN["a.py"]}, [".moshpit/roles/a.md"]),
    "only the mode of a role": ({ROLE: ("100755", MAIN[ROLE][1])}, [ROLE]),
    "a link in place of the project file": ({PROJECT: (LINK, "../a.py")}, [PROJECT]),
    "a folder in place of the project file": ({PROJECT: None, PROJECT + "/x": (FILE, "x\n")}, [PROJECT, PROJECT + "/x"]),
    "a folder in place of mcp.json": ({"tools/mcp.json": None, "tools/mcp.json/x": (FILE, "x\n")},
                                      ["tools/mcp.json", "tools/mcp.json/x"]),
    "a file nobody knows": ({".moshpit/new.yaml": (FILE, "x\n")}, [".moshpit/new.yaml"]),
    "a file nobody knows beside a record": ({".moshpit/discovery/new.md": (FILE, "x\n")}, [".moshpit/discovery/new.md"]),
    "the gate rules": ({".moshpit/gates.yaml": (FILE, "x\n")}, [".moshpit/gates.yaml"]),
    "the connector rules": ({".moshpit/discovery/sources.yaml": (FILE, "x\n")}, [".moshpit/discovery/sources.yaml"]),
    "the question bank": ({".moshpit/discovery/question-bank.yaml": (FILE, "x\n")},
                          [".moshpit/discovery/question-bank.yaml"]),
    "records that go into prompts": ({p: (FILE, "x\n") for p in IN_PROMPTS}, IN_PROMPTS),
    "a record in other letters": ({".moshpit/design/Accepted": (FILE, "2\n")}, [".moshpit/design/Accepted"]),
    "a link in place of a record": ({".moshpit/design/accepted": (LINK, "../../a.py")}, [".moshpit/design/accepted"]),
    "a folder in place of a record": ({".moshpit/design/accepted": None, ".moshpit/design/accepted/x": (FILE, "x\n")},
                                      [".moshpit/design/accepted/x"]),
    "a submodule in place of the rules": ({RULE: None, ".moshpit/rules": (SUBMODULE, "")}, [".moshpit/rules", RULE]),
    "a link in place of the roles, with its target": (
        {ROLE: None, ".moshpit/roles": (LINK, "../own"), "own/lead.md": (FILE, "x\n")},
        [".moshpit/roles", ROLE, "own/lead.md"]),
}


@pytest.mark.parametrize("branch, files", NEEDS_A_PERSON.values(), ids=NEEDS_A_PERSON)
def test_a_change_of_the_project_setup_needs_a_person(repo, branch, files):
    found = changed(repo, branch)
    assert sorted(found.files) == sorted(files)
    assert human_only("merge", found.payload())


NEEDS_NOBODY = {
    "code": {"a.py": (FILE, "x = 2\n")},
    "the records nobody works from": {p: (FILE, "x\n") for p in RECORDS},
    "a deleted record": {".moshpit/design/accepted": None},
    "names that only look like it": {"roles/x.md": (FILE, "x\n"), "docs/project.yaml": (FILE, "x\n"),
                                     "my-mcp.json": (FILE, "{}\n"), "sub/.moshpit/roles/x.md": (FILE, "x\n")},
    "a link elsewhere": {"docs": (LINK, "a.py")},
    "what the agents never load": {"CLAUDE.md": (FILE, "x\n"), ".claude/settings.json": (FILE, "{}\n"),
                                   ".claude/agents/a.md": (FILE, "x\n"), ".claude/skills/s/SKILL.md": (FILE, "x\n")},
}


@pytest.mark.parametrize("branch", NEEDS_NOBODY.values(), ids=NEEDS_NOBODY)
def test_any_other_change_needs_nobody_more(repo, branch):
    assert changed(repo, branch).payload() == {}


def test_every_file_of_the_template_needs_a_person(repo):
    top = Path(moshpit.__file__).parent / "template" / "default"
    files = [f".moshpit/{p.relative_to(top).as_posix()}" for p in top.rglob("*") if p.is_file()]
    assert len(files) > 30 and not set(RECORDS) & set(files)
    assert sorted(changed(repo, {p: (FILE, "other\n") for p in files}).files) == sorted(files)


def test_a_change_that_the_branch_takes_back_needs_nobody(repo):
    fork = commit(repo, "refs/heads/main", "HEAD", MAIN)
    there = commit(repo, "refs/heads/task/T-1", fork, {ROLE: (FILE, "new\n")})
    back = commit(repo, "refs/heads/task/T-1", there, {ROLE: MAIN[ROLE], "a.py": (FILE, "x = 2\n")})
    found = merge_guard.preview(repo, fork, back).changes
    assert merge_guard.config_changes(repo, fork, found).payload() == {}


def test_a_change_that_only_main_has_is_not_one_of_the_merge(repo):
    assert changed(repo, {"a.py": (FILE, "x = 2\n")}, main_later={ROLE: (FILE, "new\n")}).payload() == {}


def test_a_file_that_git_moves_into_the_roles_with_the_folder_main_renamed(repo):
    """Main moved `old/` to the roles, so git puts the new `old/b.md` of the branch there too."""
    texts = {n: (FILE, f"{n}\n" * 20) for n in ("x.md", "y.md")}
    found = changed(repo, {"old/b.md": (FILE, "b\n")},
                    main={ROLE: None, **{f"old/{n}": t for n, t in texts.items()}},
                    main_later={f"{to}/{n}": t if to != "old" else None
                                for to in ("old", ".moshpit/roles") for n, t in texts.items()})
    assert found.files == [".moshpit/roles/b.md"]


@pytest.mark.parametrize("link, target", [
    (".moshpit/roles", "../own"), (".moshpit/Rules", "../own"), ("tools/mcp.json", "../own/lead.md"), (".moshpit", "own"),
    (".Moshpit", "own"), (".moshpit/discovery", "../own"), (".moshpit/design/accepted", "../../own/lead.md")])
def test_with_a_link_in_main_every_change_counts(repo, link, target):
    gone = {p: None for p in MAIN if p.lower().startswith(link.lower() + "/")}
    found = changed(repo, {"own/lead.md": (FILE, "x\n")}, main={**gone, link: (LINK, target)})
    assert found.files == ["own/lead.md"]


def test_the_config_files_come_first_in_a_long_list(repo):
    many = {f".a/{n:02}": (FILE, "x\n") for n in range(30)}
    found = changed(repo, {**many, ROLE: None, ".moshpit/roles": (LINK, "../a")})
    assert found.files[:2] == [".moshpit/roles", ROLE] and found.files[-1] == "and 10 more"


def test_every_setup_file_is_named(repo):
    agents = {f".moshpit/agents/B-{n:02}.md": (FILE, "x\n") for n in range(30)}
    found = changed(repo, {**agents, PROJECT: (FILE, "id: other\n"), ROLE: (FILE, "new\n")})
    assert sorted(found.files) == sorted([*agents, PROJECT, ROLE])


def test_a_role_behind_a_linked_definition_folder_is_not_merged_on_an_automatic_approval(conn, repo):
    case = Case(conn, repo, main={".moshpit": (LINK, "cfg"), "cfg/roles/lead.md": (FILE, "old\n")},
                branch={"cfg/roles/lead.md": (FILE, "new\n")})
    conn.execute("UPDATE approval SET decider_kind = 'auto'")
    conn.commit()
    case.refused("HUMAN_ONLY")


def test_the_digest_names_the_exact_change(repo):
    one, same, other = (changed(repo, {ROLE: (FILE, text)}) for text in ("one\n", "one\n", "two\n"))
    assert one.digest == same.digest != other.digest


# the merge gate, end to end ---------------------------------------------------------------------------------------

def _text(path):
    return path.read_text() if path.exists() else ""


def _changes(files):
    """A builder whose commit has these files besides its work: {path: a function of the old text}."""
    async def fn(client, text, tools):
        if text.startswith("Task"):
            cwd = Path(client.options.cwd)
            commit_in(cwd, {"add.py": GOOD_ADD, **{n: edit(_text(cwd / n)) for n, edit in files.items()}})
            await tools.done("implemented", [])
    return fn


def _reviewed(f, files):
    """A task in review whose branch changes `files`; the reviewer accepts them."""
    return _to_merge_request(f, _changes(files), outside=[*files])


def _mode(f, mode):
    """The project lets `mode` decide merges: the lead, or nobody."""
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.execute("UPDATE gate_rule SET mode = ? WHERE project_id = 'demo' AND gate = 'merge'", (mode,))
        c.commit()


def _decide(f, a, who):
    with db.connect(f.c.app.state.db_path) as c:
        return approvals.decide(c, f.c.app.state.bus, "demo", a["id"], "approve", decider_kind=who, decider_id="A-01",
                                note="fine", reason="fine")


def _more(text):
    return text + "\nOne more line.\n"


@pytest.mark.parametrize("mode", ["auto", "lead"])
def test_a_person_decides_whatever_the_mode(build_flow, mode):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    _mode(f, mode)
    main = f.git("rev-parse", "main")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert (a["status"], a["mode"]) == ("open", "human")
    assert a["payload"]["config_changed"] == [ROLE]
    for who in ("lead", "mcp"):
        with pytest.raises(GateError) as e:
            _decide(f, a, who)
        assert e.value.code == "HUMAN_ONLY"
    assert f.git("rev-parse", "main") == main
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "done"
    assert "One more line." in f.git("show", f"main:{ROLE}")


def test_other_work_is_still_approved_by_the_mode(build_flow):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {})
    _mode(f, "auto")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["status"] == "approved" and "config_changed" not in a["payload"]


@pytest.mark.parametrize("who", ["lead", "mcp"])
def test_an_approval_by_an_agent_opens_a_gate_for_a_person(build_flow, who):  # noqa: F811
    """A gate that did not say what the branch changes, for example one from before an update."""
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    _mode(f, "lead")
    a = _raw_merge_gate(f, tid)
    _decide(f, a, who)
    main = f.git("rev-parse", "main")
    r = f.post(f"/tasks/{tid}/merge")
    assert r.status_code == 403 and r.json()["error"]["code"] == "HUMAN_ONLY", r.text
    assert f.git("rev-parse", "main") == main
    new, = f.approvals("merge")
    assert new["id"] in r.json()["error"]["message"]
    assert new["mode"] == "human" and new["payload"]["config_changed"] == [ROLE]
    f.ok(f.decide(new["id"]))
    assert f.task(tid)["status"] == "done"


@pytest.mark.parametrize("late, same", [(False, True), (True, False)], ids=["same commit", "a later commit"])
def test_the_new_gate_says_if_the_commit_is_another_one(build_flow, late, same):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    t = f.task(tid)
    a = f.ok(f.post("/approvals", {"gate": "merge", "title": "merge", "task_id": tid, "role": t["role_id"], "payload": {
        "branch": t["branch"], "head": f.git("rev-parse", t["branch"]).strip()}}), 201)
    if late:
        commit_in(t["worktree_path"], {"late.py": "x = 1\n"}, "late")
    f.ok(f.decide(a["id"]))  # a person, who was not told about the role
    assert f.task(tid)["status"] == "review"
    p = f.approvals("merge")[0]["payload"]
    assert p["config_changed"] == [ROLE] and p["same_commit"] is same
    assert ("did not run on this commit" in p["note"]) is late


def test_an_approval_counts_only_for_the_change_that_was_shown(build_flow):  # noqa: F811
    """Main changes the same role after the gate, so the merge would bring a text nobody saw."""
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    text = (f.repo / ROLE).read_text()
    commit_in(f.repo, {ROLE: text.replace("---\n", "---\n# main\n", 1)}, "a person edits the role")
    f.ok(f.decide(a["id"]))
    assert "One more line." not in f.git("show", f"main:{ROLE}") and f.task(tid)["status"] == "review"
    new, = f.approvals("merge")
    assert new["id"] != a["id"]
    f.ok(f.decide(new["id"]))
    assert f.task(tid)["status"] == "done"


def test_a_gate_that_names_no_file_does_not_count(build_flow):  # noqa: F811
    """The right digest is not enough: the person saw no file on the card."""
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE approval SET payload = json_remove(payload, '$.config_changed') WHERE id = ?", (a["id"],))
        c.commit()
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "review"
    assert f.approvals("merge")[0]["payload"]["config_changed"] == [ROLE]


@pytest.mark.parametrize("before", [True, False], ids=["before the gate", "between the gate and the merge"])
def test_a_prompt_moshpit_commits_on_main_does_not_raise_this_gate(build_flow, before):  # noqa: F811
    """The prompt editor and an approved proposal both write with save_prompt, and have a decision of their own."""
    f = build_flow
    tid = _reviewed(f, {})

    def edit():
        with db.connect(f.c.app.state.db_path) as c:
            project = c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()
            base = view(c, project, "role", "backend-dev")["base"]
            save_prompt(c, project, "role", "backend-dev", "A new prompt.\n", base, "better",
                        actor_type="human", actor_id="po")

    if before:
        edit()
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    if not before:
        edit()
    assert "config_changed" not in a["payload"]
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "done" and f.approvals("merge") == []
    assert "A new prompt." in f.git("show", f"main:{ROLE}")


def test_a_conflict_in_a_setup_file_is_a_conflict_not_a_new_gate(build_flow):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    commit_in(f.repo, {ROLE: (f.repo / ROLE).read_text() + "\nAnother line.\n"}, "a person edits the same place")
    r = f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "stuck", r
    assert f.approvals("merge") == []


def test_a_gate_for_the_right_commit_that_hides_a_dependency_change_reopens(build_flow):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {"requirements.txt": lambda text: "fake-package\n"})
    t = f.task(tid)
    a = f.ok(f.post("/approvals", {"gate": "merge", "title": "merge", "task_id": tid, "role": t["role_id"], "payload": {
        "branch": t["branch"], "head": f.git("rev-parse", t["branch"]).strip()}}), 201)
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "review"
    assert f.approvals("merge")[0]["payload"]["dependency_files"] == ["requirements.txt"]
