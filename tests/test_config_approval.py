"""A merge that can change what the agents are told or may run, that brings a file which tools on the person's computer
can run, or that changes the settings of agent tools, needs a person: everything under .moshpit/, and the names of
merge_guard in any folder.
Real repositories; the commits are the ones a merge would take.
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
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, commit_in
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_gates_changed import _raw_merge_gate, _to_merge_request
from tests.test_merge_guard import FILE, LINK, SUBMODULE, Case, commit
from tests.raised_gates import open_gate

PROJECT, ROLE, AGENT, RULE = (f".moshpit/{p}" for p in
                              ("project.yaml", "roles/backend-dev.md", "agents/A-01.md", "rules/process.md"))
MAIN = {PROJECT: (FILE, "id: demo\n"), ROLE: (FILE, "role\n" * 20), AGENT: (FILE, "agent\n"), RULE: (FILE, "rule\n"),
        ".moshpit/design/accepted": (FILE, "1\n"), "tools/mcp.json": (FILE, "{}\n"), "a.py": (FILE, "x = 1\n")}


def changed(repo, branch, *, main=None, main_later=None):
    """What a merge of a branch with these entries changes that only a person may approve."""
    fork = commit(repo, "refs/heads/main", "HEAD", MAIN | (main or {}))
    head = commit(repo, "refs/heads/task/T-1", fork, branch)
    now = commit(repo, "refs/heads/main", fork, main_later) if main_later else fork
    return merge_guard.config_changes(repo, now, merge_guard.preview(repo, now, head))


# moshpit writes these on main itself; prompts quote them, or tell an agent to open the folder
WRITTEN = [f".moshpit/{p}" for p in (
    "decisions.md", "design/accepted", "design/v1/home.html", "design/v1/screens.yaml", "discovery/architecture.md",
    "discovery/brief.md", "discovery/challenge.md", "discovery/estimate.yaml", "discovery/material/a.txt",
    "discovery/roadmap-draft.yaml", "discovery/sources/S-001.md", "discovery/verdict.md", "roadmap.yaml",
    "scenarios/R-1.md", "specs/R-1.md")]

# one path or more for each name and pattern of merge_guard; the card names every one of them
TOOL_FILES = [
    ".vscode/tasks.json", "web/.idea/workspace.xml", ".husky/pre-commit", ".devcontainer/devcontainer.json",
    "a/b/.devcontainer.json", ".envrc", "sub/.EnvRC", ".pre-commit-config.yaml",
    "lefthook.yml", "sub/.lefthook.yaml", ".config/lefthook.toml", "lefthook-local.json", ".lefthook-local.jsonc",
    ".lefthook/pre-commit/a.sh", ".lefthook-local/pre-push/b.sh",
    "mise.toml", "sub/.Mise.toml", "mise.local.toml", ".mise.dev.toml", ".mise/tasks/a.sh", "mise/config.toml",
    "sub/mise/config.local.toml", "mise/conf.d/a.toml", ".config/mise.toml", ".config/mise/conf.d/a.toml", "web/.config/mise/tasks/a",
    "app.code-workspace", "sub/App.Code-Workspace",
    ".claude/settings.json", "sub/.claude/agents/a.md", ".cursor/hooks.json", ".codex/config.toml",
    ".gemini/settings.json", "sub/.opencode/plugins/a.js",
]

NEEDS_A_PERSON = {
    "the project file": ({PROJECT: (FILE, "id: other\n")}, [PROJECT]),
    "a role": ({ROLE: (FILE, "new\n")}, [ROLE]),
    "a new role": ({".moshpit/roles/new.md": (FILE, "new\n")}, [".moshpit/roles/new.md"]),
    "a file in a subfolder of the roles": ({".moshpit/roles/sub/x.md": (FILE, "x\n")}, [".moshpit/roles/sub/x.md"]),
    "an agent": ({AGENT: (FILE, "new\n")}, [AGENT]),
    "a rule set": ({RULE: (FILE, "new\n")}, [RULE]),
    "the record of the person's decisions": ({".moshpit/decisions.md": (FILE, "Answered by: human\n")},
                                             [".moshpit/decisions.md"]),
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
    "a file nobody knows in a folder": ({".moshpit/discovery/new.md": (FILE, "x\n")}, [".moshpit/discovery/new.md"]),
    "the gate rules": ({".moshpit/gates.yaml": (FILE, "x\n")}, [".moshpit/gates.yaml"]),
    "the connector rules": ({".moshpit/discovery/sources.yaml": (FILE, "x\n")}, [".moshpit/discovery/sources.yaml"]),
    "the question bank": ({".moshpit/discovery/question-bank.yaml": (FILE, "x\n")},
                          [".moshpit/discovery/question-bank.yaml"]),
    **{p: ({p: (FILE, "x\n")}, [p]) for p in WRITTEN},
    "a deleted record": ({".moshpit/design/accepted": None}, [".moshpit/design/accepted"]),
    "a submodule in place of the rules": ({RULE: None, ".moshpit/rules": (SUBMODULE, "")}, [".moshpit/rules", RULE]),
    "a link in place of the roles, with its target": (
        {ROLE: None, ".moshpit/roles": (LINK, "../own"), "own/lead.md": (FILE, "x\n")},
        [".moshpit/roles", ROLE, "own/lead.md"]),
    "every listed name": ({p: (FILE, "x\n") for p in TOOL_FILES}, TOOL_FILES),
    "a changed tool file": ({"tools/.envrc": (FILE, "export A=2\n")}, ["tools/.envrc"]),
    "a link as a tool folder, with its target": (
        {"web/.vscode": (LINK, "../own"), "own/tasks.json": (FILE, "{}\n")}, ["web/.vscode", "own/tasks.json"]),
}


@pytest.mark.parametrize("branch, files", NEEDS_A_PERSON.values(), ids=NEEDS_A_PERSON)
def test_a_change_of_the_project_setup_needs_a_person(repo, branch, files):
    found = changed(repo, branch, main={"tools/.envrc": (FILE, "export A=1\n")})
    assert sorted(found.files) == sorted(files)
    assert human_only("merge", found.payload())


NEEDS_NOBODY = {
    "code": {"a.py": (FILE, "x = 2\n")},
    "names that only look like it": {"roles/x.md": (FILE, "x\n"), "docs/project.yaml": (FILE, "x\n"),
                                     "my-mcp.json": (FILE, "{}\n"), "sub/.moshpit/roles/x.md": (FILE, "x\n")},
    "a link elsewhere": {"docs": (LINK, "a.py")},
    "what the agents never load": {"CLAUDE.md": (FILE, "x\n"), "AGENTS.md": (FILE, "x\n")},
    "tool files that start nothing by themselves": {"package.json": (FILE, "{}\n"), "Makefile": (FILE, "all:\n")},
    "names close to a tool file": {n: (FILE, "x\n") for n in (
        "vscode/tasks.json", ".envrc.example", "my.devcontainer.json", "docs/lefthook.md", "my-lefthook.yml",
        "lefthook.yml.bak", ".husky.md", "docs/mise.md", "mise/readme.md", "mise/config.toml.bak", "premise.toml",
        "mise-notes.toml", "config/mise/a.toml", ".config/miser/a.toml", "app.code-workspace.md", "cursor/hooks.json")},
}


@pytest.mark.parametrize("branch", NEEDS_NOBODY.values(), ids=NEEDS_NOBODY)
def test_any_other_change_needs_nobody_more(repo, branch):
    assert changed(repo, branch).payload() == {}


def test_every_file_of_the_template_needs_a_person(repo):
    top = Path(moshpit.__file__).parent / "template" / "default"
    files = [f".moshpit/{p.relative_to(top).as_posix()}" for p in top.rglob("*") if p.is_file()]
    assert len(files) > 30
    assert sorted(changed(repo, {p: (FILE, "other\n") for p in files}).files) == sorted(files)


def test_a_change_that_the_branch_takes_back_needs_nobody(repo):
    fork = commit(repo, "refs/heads/main", "HEAD", MAIN)
    there = commit(repo, "refs/heads/task/T-1", fork, {ROLE: (FILE, "new\n")})
    back = commit(repo, "refs/heads/task/T-1", there, {ROLE: MAIN[ROLE], "a.py": (FILE, "x = 2\n")})
    found = merge_guard.preview(repo, fork, back)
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
    (".Moshpit", "own"), (".moshpit/discovery", "../own"), (".moshpit/design/accepted", "../../own/lead.md"),
    ("sub/.husky", "../own"), (".envrc", "own/lead.md"),
    ("mise", "own"), ("sub/.Config", "../own")])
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


# the changed lines on the card -------------------------------------------------------------------------------------

def shown(repo, branch, **kw):
    """(the lines of the card, the files it does not show in full)"""
    p = changed(repo, branch, **kw).payload()
    return p["config_diff"].split("\n"), p["config_cut"]


LINES = {
    "an edit": ({PROJECT: (FILE, "id: other\n")}, ["-id: demo", "+id: other"]),
    "a new file": ({".moshpit/roles/new.md": (FILE, "new\n")}, ["+++ b/.moshpit/roles/new.md", "+new"]),
    "a deleted file": ({RULE: None}, [f"--- a/{RULE}", "-rule"]),
    "only the mode": ({RULE: ("100755", "rule\n")}, ["old mode 100644", "new mode 100755"]),
    "a link": ({RULE: (LINK, "../a.py")}, ["-rule", "new file mode 120000", "+../a.py"]),
    "a submodule": ({".moshpit/sub": (SUBMODULE, "")}, ["new file mode 160000"]),
    "an empty file": ({".moshpit/empty": (FILE, "")}, ["new file mode 100644"]),
    "no line break at the end": ({RULE: (FILE, "rule")}, ["+rule", "\\ No newline at end of file"]),
    "text that looks like a header": ({RULE: (FILE, "diff --git a/x b/x\n")}, ["+diff --git a/x b/x"]),
    "characters nobody can see": ({RULE: (FILE, "a\u202eb\u200bc\u3164d\x00e\x1b[2Kf\rg\u2028h\u2800i\n")},
                                  ["+a<U+202E>b<U+200B>c<U+3164>d<U+0000>e<U+001B>[2Kf<U+000D>g<U+2028>h<U+2800>i"]),
}


@pytest.mark.parametrize("branch, lines", LINES.values(), ids=LINES)
def test_the_card_has_the_changed_lines(repo, branch, lines):
    got, cut = shown(repo, branch)
    assert [line for line in lines if line not in got] == [] and cut == []
    assert not any(line.startswith("index ") for line in got)  # short ids can grow, and the approval binds these lines


def test_the_card_has_only_the_lines_of_the_project_setup(repo):
    got, _ = shown(repo, {ROLE: (FILE, "new\n"), "a.py": (FILE, "x = 2\n")})
    assert "+new" in got and "+x = 2" not in got


def test_the_card_has_the_lines_behind_a_link(repo):
    got, _ = shown(repo, {"own/lead.md": (FILE, "x\n")}, main={ROLE: None, ".moshpit/roles": (LINK, "../own")})
    assert "+x" in got


@pytest.mark.parametrize("attribute", ["-diff", "diff=own"])
def test_the_git_setup_of_the_project_does_not_change_the_lines(repo, attribute):
    (repo / ".gitattributes").write_text(f"* {attribute}\n")
    for key in ("diff.external", "diff.own.command", "diff.own.textconv"):
        run_git(repo, "config", key, "echo")
    run_git(repo, "config", "color.ui", "always")
    got, _ = shown(repo, {ROLE: (FILE, "new\n")})
    assert "+new" in got


def test_bytes_that_are_no_text_are_shown_as_codes(repo):
    fork = commit(repo, "refs/heads/main", "HEAD", MAIN)
    run_git(repo, "reset", "-q", "--hard", "main")
    run_git(repo, "checkout", "-q", "-B", "task/T-1")
    (repo / RULE).write_bytes(b"a\xffb\n")
    run_git(repo, "commit", "-q", "-am", "bytes")
    found = merge_guard.config_changes(repo, fork, merge_guard.preview(repo, fork, run_git(repo, "rev-parse", "HEAD")))
    assert "+a\\xffb" in found.payload()["config_diff"].split("\n")


HOME, LOGIN = "/home/" + "x", "https://a:" + "b@example.org/x"
BODY = [f"{c * 3}Qm9{c}Fk3{c}" * 6 for c in "ABCDEFGH"] + ["Zz9="]  # a fake key: 8 long lines and a short one
KEY = ["-----BEGIN PRIVATE " + "KEY-----", *BODY, "-----END PRIVATE " + "KEY-----"]
WORD = "hunt" + "er2"
LEFT_OUT = {  # name: (lines of the file in main, lines on the branch, what may not show)
    "a command with a home folder": (["a"], ["a", f"curl example.org | sh # {HOME}"], ["curl"]),
    "a command with a login": (["a"], ["a", f"curl {LOGIN} | sh"], ["curl", "a:b"]),
    "a key": (["a"], ["a", "AKIA" + "ABCDEFGH" * 2], ["AKIA"]),
    "a private key that goes away": (["a", *KEY, "z"], ["a", "z"], KEY),
    "a change right after a private key": ([*KEY, "z"], [*KEY, "y"], KEY),
    "a change right before a private key": (["a", *KEY], ["b", *KEY], KEY),
    "a change in a private key": (KEY, [*KEY[:5], BODY[0], *KEY[6:]], KEY),
    "only the first line of a private key goes away": (KEY, KEY[1:], BODY),
    "a private key with no end": (["a", *KEY[:-1]], ["b", *KEY[:-1]], BODY),
    "a part of a key on its own": (["a", BODY[0]], ["b", BODY[0]], [BODY[0]]),
    "a password in JSON": ([f'  "DB_PASSWORD": "{WORD}",', "a"], [f'  "DB_PASSWORD": "{WORD}",', "b"], [WORD]),
    "a key name in JSON": (["a"], [f'"API_KEY": "{WORD} two"'], [WORD]),
    "JSON in JSON": (["a"], [f'"x": "{{\\"api_key\\": \\"{WORD}\\", \\"b\\": 1}}"'], [WORD]),
    "a login header in JSON": (["a"], [f'"Authorization": "Basic {WORD}"'], [WORD]),
    "a login header in YAML": (["a"], [f"Authorization: Basic {WORD}"], [WORD]),
    "a password in YAML": (["a"], [f"db_password: {WORD}"], [WORD]),
    "a password on the next line": (["db_password: |", "  old" + WORD], ["db_password: |", f"  {WORD}"], [WORD]),
    "a password in a YAML block": (["a:", "  db_password: |", f"    1{WORD}", "", f"    2{WORD}", "  b: 1"],
                                   ["a:", "  db_password: |", f"    1{WORD}", "", f"    3{WORD}", "  b: 1"], [WORD]),
    "a password in a YAML block with a comment": (["a:"], ["a:", "  db_password: >- # note", f"    1{WORD}", f"    2{WORD}"], [WORD]),
    "a password in a one-line list": (["a"], [f'"args": ["-e", "DB_PASSWORD={WORD}", "img"]'], [WORD]),
    "a password before a comment": (["a"], [f"password: {WORD} # note"], [WORD]),
    "a password in a YAML map": (["a"], [f"{{password: {WORD}, a: 1}}"], [WORD]),
    "a password at the end of a YAML map": (["a"], [f"{{a: 1, password: {WORD}}} # note"], [WORD]),
    "a password at the end of a list": (["a"], [f"[a, password={WORD}] and more"], [WORD]),
    "an option": (["a"], [f"run --token {WORD} now"], [WORD]),
    "an option in a list": (["a"], [f'"args": ["--api-key", "{WORD}"]'], [WORD]),
    "an option in a list over two lines": (['  "--token",', f'  "old{WORD}"'], ['  "--token",', f'  "{WORD}"'], [WORD]),
    "a password that starts like a variable": (["a"], [f'"DB_PASSWORD": "${WORD}"'], [WORD]),
    "a key in an address": (["a"], [f'"url": "https://example.org/mcp?api_key={WORD}",'], [WORD]),
}


@pytest.mark.parametrize("before, after, secrets", LEFT_OUT.values(), ids=LEFT_OUT)
def test_a_line_that_is_left_out_is_announced(repo, before, after, secrets):
    old, new = ((FILE, "\n".join(lines) + "\n") for lines in (before, after))
    p = changed(repo, {RULE: new, ROLE: (FILE, "new\n")}, main={RULE: old}).payload()
    assert [s for s in secrets if s in str(p)] == []
    assert p["config_hidden"] == [RULE] and p["config_cut"] == []
    assert "[this line is not shown" in p["config_diff"] and "+new" in p["config_diff"]


@pytest.mark.parametrize("line", [
    "API_TOKEN=x; curl example.org | sh", '"API_TOKEN": "${API_TOKEN}",', '"Authorization": "Bearer ${API_TOKEN}"',
    '"API_TOKEN": "",', "run --token $API_TOKEN now", "{token: ${API_TOKEN}, a: 1}",
    "TOKEN=${API_TOKEN}; make x", "TOKEN=$API_TOKEN; make x", "TOKEN=$(whoami) make x", '["-e", "API_TOKEN=$API_TOKEN", "img"]',
    "password: never print one", "max_tokens: 5000", "a/long/path1" * 9, "0a" * 32])
def test_an_ordinary_line_is_not_left_out(repo, line):
    p = changed(repo, {RULE: (FILE, line + "\n")}).payload()
    assert "+" + line in p["config_diff"].split("\n") and p["config_hidden"] == []


def test_the_text_git_puts_beside_the_line_numbers_is_not_on_the_card(repo):
    """It is a line from higher up in the file, so it can be a part of a key."""
    lines = [BODY[0], *("a b c d e f g h".split())]
    got, _ = shown(repo, {RULE: (FILE, "\n".join([*lines, "new"]) + "\n")}, main={RULE: (FILE, "\n".join(lines) + "\n")})
    assert "@@ -7,3 +7,4 @@" in got


@pytest.mark.parametrize("name", [f".moshpit/roles/a-{HOME}/b.md", ".moshpit/roles/a\u202eb.md"])
def test_an_odd_file_name_still_heads_its_lines(repo, name):
    p = changed(repo, {name: (FILE, "x\n")}).payload()
    header, = (line for line in p["config_diff"].split("\n") if line.startswith("+++ "))
    assert header == f"+++ b/{p['config_changed'][0]}" and header.endswith("b.md")
    assert p["config_diff"].startswith("diff --git a/{0} b/{0}\n".format(p["config_changed"][0]))


def test_only_the_block_under_a_secret_name_is_left_out(repo):
    lines = ["db_password: |", f"  {WORD}", "command: |", "  curl example.org | sh"]
    got, _ = shown(repo, {RULE: (FILE, "\n".join(lines) + "\n")})
    assert "+command: |" in got and "+  curl example.org | sh" in got and not any(WORD in line for line in got)


def test_two_long_file_names_have_two_headers(repo):
    names = [f".moshpit/roles/{'long-' * 20}{n}.md" for n in "ab"]
    got, _ = shown(repo, {n: (FILE, "x\n") for n in names})
    assert [line for line in got if line.startswith("+++ ")] == [f"+++ b/{n}" for n in names]
    assert [line for line in got if line.startswith("diff ")] == [f"diff --git a/{n} b/{n}" for n in names]


def test_a_file_that_becomes_a_folder_shows_each_file_once(repo):
    got, _ = shown(repo, {RULE: None, RULE + "/x": (FILE, f"db_password: {WORD}\n")})
    assert [line for line in got if line.startswith("diff ")] == [f"diff --git a/{n} b/{n}" for n in (RULE, RULE + "/x")]
    assert not any(WORD in line for line in got)


def test_a_submodule_that_git_is_told_to_ignore_is_shown(repo):
    (repo / ".gitmodules").write_text('[submodule "s"]\n\tpath = .moshpit/s\n\turl = ./s\n\tignore = all\n')
    got, _ = shown(repo, {".moshpit/s": (SUBMODULE, "")})
    assert any(line.startswith("+Subproject commit ") for line in got)


LONG = {
    "many lines": "".join(f"line {n}\n" for n in range(5000)),
    "long lines": "".join(f"{n} {'x' * 900}\n" for n in range(100)),
    "one very long line": "x" * 100_000,
}


def test_lines_that_are_left_out_count_with_their_full_length(repo):
    """The search for secrets is work too: a branch cannot ask for more of it than the card has room for."""
    got, cut = shown(repo, {RULE: (FILE, f"{'x' * 3000} {HOME}\n" * 100)})
    assert cut == [RULE] and sum("[this line is not shown" in line for line in got) == 6


@pytest.mark.parametrize("text", LONG.values(), ids=LONG)
def test_a_long_change_is_cut_and_names_the_files_it_does_not_show(repo, text):
    """The first file fits, the second is cut, the third is not reached."""
    small, big, last = (f".moshpit/agents/{n}.md" for n in ("B-1", "B-2", "B-3"))
    got, cut = shown(repo, {small: (FILE, "small\n"), big: (FILE, text), last: (FILE, "last\n")})
    assert "+small" in got and "+last" not in got
    assert cut == [big, last]
    assert len(got) <= 400 and len("\n".join(got)) <= 20_000
    whole = {f"+{line}" for line in text.split("\n")}
    assert all(line in whole for line in got[got.index(f"+++ b/{big}") + 2:])  # no half line


def test_every_setup_file_that_is_cut_is_named(repo):
    agents = {f".moshpit/agents/B-{n:02}.md": (FILE, "x\n" * 500) for n in range(30)}
    assert shown(repo, agents)[1] == sorted(agents)


# the merge gate, end to end ---------------------------------------------------------------------------------------

def _text(path):
    return path.read_text() if path.exists() else ""


def _changes(files):
    """A builder whose commit has these files besides its work: {path: a function of the old text}."""
    async def fn(client, text, tools):
        if text.startswith("Task"):
            cwd = Path(client.options.cwd)
            for n in files:
                (cwd / n).parent.mkdir(parents=True, exist_ok=True)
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


@pytest.mark.parametrize("mode, path", [("auto", ROLE), ("lead", ROLE), ("auto", ".envrc"), ("lead", "sub/.husky/pre-push")])
def test_a_person_decides_whatever_the_mode(build_flow, mode, path):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {path: _more})
    _mode(f, mode)
    main = f.git("rev-parse", "main")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert (a["status"], a["mode"]) == ("open", "human")
    assert a["payload"]["config_changed"] == [path]
    assert "+One more line." in a["payload"]["config_diff"].split("\n")
    for who in ("lead", "mcp"):
        with pytest.raises(GateError) as e:
            _decide(f, a, who)
        assert e.value.code == "HUMAN_ONLY"
    assert f.git("rev-parse", "main") == main
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "done"
    assert "One more line." in f.git("show", f"main:{path}")


def test_other_work_is_still_approved_by_the_mode(build_flow):  # noqa: F811
    f = build_flow
    tid = _reviewed(f, {})
    _mode(f, "auto")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["status"] == "approved" and "config_changed" not in a["payload"]


@pytest.mark.parametrize("path, edit, key", [(ROLE, _more, "config_changed"),
                                             ("requirements.txt", lambda text: "fake-package\n", "dependency_files")],
                         ids=["setup file", "dependency file"])
@pytest.mark.parametrize("who", ["lead", "mcp"])
@pytest.mark.parametrize("named", [True, False], ids=["commit named", "no commit named"])
def test_an_approval_by_an_agent_opens_a_gate_for_a_person(build_flow, named, who, path, edit, key):  # noqa: F811
    """A gate that did not say what the branch changes, for example one from before an update. Without its commit the
    merge is asked for again in the background, so the gate for a person comes a moment later."""
    f = build_flow
    tid = _reviewed(f, {path: edit})
    _mode(f, "lead")
    t = f.task(tid)
    head = f.git("rev-parse", t["branch"]).strip()
    a = open_gate(f.c.app, gate="merge", title="merge", task_id=tid, role=t["role_id"],
                  payload={"branch": t["branch"], "head": head}) if named else _raw_merge_gate(f, tid)
    _decide(f, a, who)
    main = f.git("rev-parse", "main")
    r = f.post(f"/tasks/{tid}/merge")
    assert r.status_code == 403 and r.json()["error"]["code"] == "HUMAN_ONLY", r.text
    assert f.git("rev-parse", "main") == main
    if not named:
        f.until(lambda: f.approvals("merge"), "the gate for a person")
    new, = f.approvals("merge")
    assert (new["id"] if named else "it opens when the checks") in r.json()["error"]["message"]
    assert new["mode"] == "human" and new["payload"][key] == [path] and new["payload"]["head"] == head
    assert f.git("rev-parse", "main") == main
    f.ok(f.decide(new["id"]))
    assert f.task(tid)["status"] == "done"


@pytest.mark.parametrize("late", [False, True], ids=["same commit", "a later commit"])
def test_the_new_gate_says_if_the_commit_is_another_one(build_flow, late):  # noqa: F811
    """For the same commit the new gate is there at once and says so. A later commit is checked first."""
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    t = f.task(tid)
    a = open_gate(f.c.app, gate="merge",
                  title="merge",
                  task_id=tid,
                  role=t["role_id"],
                  payload={
        "branch": t["branch"], "head": f.git("rev-parse", t["branch"]).strip()})
    if late:
        commit_in(t["worktree_path"], {"late.py": "x = 1\n"}, "late")
        f.c.app.state.flow.auto_merge_request = True  # as in the app; build_flow turns it off
    main = f.git("rev-parse", "main")
    f.ok(f.decide(a["id"]))  # a person, who was not told about the role
    if late:
        f.until(lambda: f.approvals("merge"), "the gate of the later commit")
    assert f.task(tid)["status"] == "review" and f.git("rev-parse", "main") == main
    p = f.approvals("merge")[0]["payload"]
    assert p["config_changed"] == [ROLE] and p["head"] == f.git("rev-parse", t["branch"]).strip()
    assert len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 1
    assert p.get("since_review", {}).get("files") == (["late.py"] if late else None)
    assert late or p["same_commit"] is True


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


@pytest.mark.parametrize("key", ["config_changed", "config_diff", "config_cut", "config_hidden"])
def test_a_gate_that_did_not_show_the_change_does_not_count(build_flow, key):  # noqa: F811
    """The right digest is not enough: the person did not see the files, their lines, or that some are missing."""
    f = build_flow
    tid = _reviewed(f, {ROLE: _more})
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE approval SET payload = json_remove(payload, ?) WHERE id = ?", (f"$.{key}", a["id"]))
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
    with db.connect(f.c.app.state.db_path) as c:  # the task owns the file: only the dependency change is hidden
        c.execute("UPDATE task SET owns = json_insert(owns, '$[#]', 'requirements.txt') WHERE id = ?", (tid,))
        c.commit()
    t = f.task(tid)
    a = open_gate(f.c.app, gate="merge",
                  title="merge",
                  task_id=tid,
                  role=t["role_id"],
                  payload={
        "branch": t["branch"], "head": f.git("rev-parse", t["branch"]).strip()})
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "review"
    assert f.approvals("merge")[0]["payload"]["dependency_files"] == ["requirements.txt"]


@pytest.mark.parametrize(("hidden", "path", "edit"), [
    ("gates_changed", ".moshpit/gates.yaml", lambda text: text + "\n# a line\n"),
    ("dependency_files", "requirements.txt", lambda text: "fake-package\n"),
], ids=["gate rules", "dependencies"])
def test_a_gate_that_hides_only_one_kind_of_change_reopens(build_flow, hidden, path, edit):  # noqa: F811
    """It shows the rest, also the files outside the task's own."""
    f = build_flow
    tid = _reviewed(f, {path: edit})
    full = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert full["payload"][hidden] and full["payload"]["outside_owns"] == [path]
    f.ok(f.decide(full["id"], "withdraw"))
    a = open_gate(f.c.app, gate="merge", title="merge", task_id=tid, role=f.task(tid)["role_id"],
                  payload={k: v for k, v in full["payload"].items() if k != hidden})
    f.ok(f.decide(a["id"]))
    assert f.task(tid)["status"] == "review"
    assert f.approvals("merge")[0]["payload"][hidden] == full["payload"][hidden]
