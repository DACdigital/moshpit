"""Text posted to a git host must not ping a person, close an issue or run a quick action: every posting path on both
hosts, the one function they all go through, and a static check that no call to a host goes round it."""

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

import moshpit
from moshpit.integrations import forge
from tests.forge_helpers import scoped_github, scoped_gitlab
from tests.test_forge import FILES, Fail, FakeGh
from tests.test_gitlab import FakeGlab

ZWJ = "\u200d"
LOUD = "ping @octocat\nFixes #1\n/merge"
# a finding on a line of the diff, and one without a place
ROUND = {"verdict": "changes", "summary": LOUD, "findings": [
    {"severity": "blocking", "file": "src/a.py", "line": 12, "text": LOUD},
    {"severity": "nit", "file": None, "line": None, "text": LOUD}]}


def assert_quiet(*texts: str) -> None:
    assert texts
    for text in texts:
        assert not re.search(r"(?<![A-Za-z0-9_])@\w", text), text
        assert not forge.CLOSING_KEYWORD.search(text), text
        assert not re.search(r"(?m)^\s*/[A-Za-z]", text), text
        assert "octocat" in text and "merge" in text


def sent(stdins) -> list[str]:
    """Every posted text of the payloads."""
    out: list[str] = []

    def walk(v, key=""):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif key in ("body", "title"):
            out.append(v)

    for s in stdins:
        if s:
            walk(json.loads(s))
    return out


@pytest.mark.parametrize("answers", [{"pulls/5/files": FILES, "pulls/5/reviews": {"id": 77}},
                                     {"pulls/5/files": FILES, "pulls/5/reviews": Fail("HTTP 422")}],
                         ids=["inline", "all in the body after a 422"])
def test_a_github_review_is_posted_quiet(answers):
    gh = FakeGh(answers)
    try:
        scoped_github(gh, cwd="/repo").post_review(5, ROUND, "u1")
    except KeyError:
        pass  # the fake answers the retry with no review id; what was sent is what counts
    assert_quiet(*sent(stdin for _, stdin in gh.calls))


def test_a_github_reply_is_posted_quiet():
    gh = FakeGh()
    scoped_github(gh).reply(5, 501, LOUD)
    assert_quiet(*sent(stdin for _, stdin in gh.calls))


def test_a_github_pull_request_is_opened_quiet(tmp_path):
    gh = FakeGh({"--method": {"number": 3}, "pulls?head": []})
    forge.GitHubPulls("acme/repo", "FAKE", gh, data_dir=tmp_path).create_pr("task/T-1", "main", LOUD, LOUD)
    texts = sent(stdin for _, stdin in gh.calls)
    assert len(texts) == 2
    assert_quiet(*texts)


def gitlab_sent(glab: FakeGlab) -> list[str]:
    return [b["body"] for _, _, b in glab.writes() if "body" in b]


def test_a_gitlab_review_is_posted_quiet():
    glab = FakeGlab()
    scoped_gitlab(glab, cwd="/repo").post_review(7, ROUND, "u1")
    assert len(gitlab_sent(glab)) == 2  # a discussion and the note
    assert_quiet(*gitlab_sent(glab))


def test_a_gitlab_reply_is_posted_quiet():
    glab = FakeGlab(discussions=[[{"id": "d1", "notes": [{"id": 501}]}]])
    scoped_gitlab(glab).reply(7, 501, LOUD)
    assert_quiet(*gitlab_sent(glab))


@pytest.mark.parametrize("reject", [(), (12,)], ids=["the discussion", "a finding moved to the note"])
def test_a_quieted_gitlab_round_is_found_again(reject):
    glab = FakeGlab(keep_discussions=True, reject_lines=reject)
    host = scoped_gitlab(glab, cwd="/repo")
    posted = host.post_review(7, ROUND, "u1")
    assert host.find_posted(7, ROUND, "u1", {}) == posted


# the one function ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["/merge", "a\n  /close", "a\r\n\t/label ~x", "a\r/assign", "\u00a0/approve"])
def test_a_line_that_starts_with_a_slash_is_broken(text):
    out = forge.neutralise(text)
    assert f"{ZWJ}/" in out and out.replace(ZWJ, "") == text


@pytest.mark.parametrize("text", ["see src/a.py", "a // b", "// comment", "~/x", "1\n/ 2"])
def test_other_slashes_are_kept(text):
    assert forge.neutralise(text) == text


@pytest.mark.parametrize("text", ["closing #1", "Fixing: #2", "Resolving group/sub/project#3", "Implements #4",
                                  "Closes issue #5", "Fixes issues #6", "Fixes project#7", "Closes my-project#12",
                                  f"Fixes {'a/' * 250}#1"])
def test_the_gitlab_closing_forms_are_broken(text):
    out = forge.neutralise(text)
    assert ZWJ in out and out.replace(ZWJ, "") == text


@pytest.mark.parametrize("text", [f"Fixes {'a' * 501}#1", f"Fixes {'a/' * 251}#1"],
                         ids=["a longer name", "a longer path"])
def test_the_search_for_a_reference_is_bounded(text):
    assert forge.neutralise(text) == text  # the match must not scan without end


@pytest.mark.parametrize("text", ["a &#64;octocat", "a &#x40;octocat", "a &#X40;octocat", "a &#64octocat",
                                  "a &commat;octocat", "Fixes &num;1", "Fixes &#35;1", "Fixes&nbsp;#1"])
def test_a_character_reference_is_broken(text):
    out = forge.neutralise(text)
    assert not re.search(r"&(?:#[0-9]|#[xX][0-9A-Fa-f]|[A-Za-z][A-Za-z0-9]*;)", out), out
    assert out.replace(ZWJ, "") == text and forge.neutralise(out) == out


@pytest.mark.parametrize("text", ["?a=1&b=2", "R&D x", "a && b;", "&# 1", "Tom & Jerry;"])
def test_an_ampersand_that_is_no_reference_is_kept(text):
    assert forge.neutralise(text) == text


def test_neutralising_twice_changes_nothing():
    once = forge.neutralise(LOUD)
    assert forge.neutralise(once) == once


def run(tmp_path, argv, stdin=None):
    seen = []

    def runner(a, stdin=None, cwd=None, env=None):
        seen.append(stdin)
        return subprocess.CompletedProcess(a, 0, "", "")

    forge.run_tool(runner, "gh", argv, stdin=stdin, token="FAKE", data_dir=tmp_path)
    return seen


def test_every_text_field_of_a_payload_is_neutralised_and_names_are_kept(tmp_path):
    payload = {"description": "@octocat", "commit_message": "Fixes #1", "nested": [{"note": "/merge"}],
               "head": "@x", "path": "@scope/a.js", "new_path": "@scope/a.js", "line": 3}
    got = json.loads(run(tmp_path, ["api", "x"], json.dumps(payload))[0])
    assert got == {"description": f"@{ZWJ}octocat", "commit_message": f"F{ZWJ}ixes #1",
                   "nested": [{"note": f"{ZWJ}/merge"}], "head": "@x", "path": "@scope/a.js",
                   "new_path": "@scope/a.js", "line": 3}


@pytest.mark.parametrize("argv", [["pr", "comment", "1", "--body", "x"], ["pr", "comment", "1", "-b", "x"],
                                  ["pr", "edit", "1", "--title=x"], ["pr", "comment", "1", "--body-file", "-"],
                                  ["api", "x", "-f", "body=x"], ["api", "x", "-F", "description=@f"],
                                  ["api", "notes?body=x"], ["api", "x", "-fbody=x"], ["api", "x", "--field=body=x"],
                                  ["api", "x", "--raw-field=body=x"], ["pr", "comment", "1", "-bx"],
                                  ["pr", "close", "1", "-c", "x"], ["pr", "close", "1", "--comment=x"],
                                  ["release", "create", "v", "--notes", "x"], ["api", "x", "--input", "payload.json"],
                                  ["pr", "comment", "1", "-F", "note.md"]])
def test_text_in_the_arguments_is_refused(tmp_path, argv):
    with pytest.raises(forge.ForgeError, match="JSON"):
        run(tmp_path, argv)


def test_input_that_is_not_json_is_refused(tmp_path):
    with pytest.raises(forge.ForgeError, match="JSON"):
        run(tmp_path, ["api", "x", "--input", "-"], "body=@octocat")


# no way round it -------------------------------------------------------------------------------------------------

RUNNERS = {"runner", "default_runner", "run"}  # the names a host client keeps its runner under
TOOLS = {"gh", "glab"}


def _round_the_function(source: str, home: bool = False) -> list[int]:
    """Lines that start gh or glab, or build their env, outside `run_tool`. Only its own module (`home`) has it, and there
    `asked_first`, which wraps the runner for it, may make that one call."""
    tree = ast.parse(source)
    inside = {n for f in ast.walk(tree) if home and isinstance(f, ast.FunctionDef) and f.name in ("run_tool", "asked_first")
              for n in ast.walk(f) if f.name == "run_tool" or ast.unparse(n) == "runner(argv, **kw)"}
    bad = []
    for node in ast.walk(tree):
        if node in inside or not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        own_runner = name in RUNNERS and (isinstance(f, ast.Name) and name != "run" or (
            isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "self"))
        first = node.args[0] if node.args else None
        literal = (isinstance(first, ast.List) and first.elts and isinstance(first.elts[0], ast.Constant)
                   and first.elts[0].value in TOOLS)
        wrapped = isinstance(f, ast.Call) and ast.unparse(f.func).split(".")[-1] == "asked_first"
        if name == "tool_env" or own_runner or literal or wrapped:
            bad.append(node.lineno)
    return bad


def test_every_host_call_goes_through_run_tool():
    root = Path(moshpit.__file__).parent
    found = {str(p): _round_the_function(p.read_text(), p == root / "integrations" / "forge.py") for p in sorted(root.rglob("*.py"))}
    assert {k: v for k, v in found.items() if v} == {}


@pytest.mark.parametrize("source", ["def post(self):\n    self.run(['x'])", "def post(runner):\n    runner(['x'])",
                                    "subprocess.run(['gh', 'pr', 'comment'])", "env = tool_env('gh', t, h, d)",
                                    "def asked_first(x):\n    subprocess.run(['gh', 'x'])",
                                    "forge.asked_first(runner, ask)(['x'], stdin=s)"])
def test_the_check_sees_a_call_that_goes_round(source):
    assert _round_the_function(source) and _round_the_function(source, home=True)


@pytest.mark.parametrize("name", ["run_tool", "asked_first"])
def test_the_names_are_allowed_in_their_own_module_only(name):
    source = f"def {name}(runner, argv, **kw):\n    runner(argv, **kw)"
    assert _round_the_function(source) and not _round_the_function(source, home=True)
