"""The tests a pull request that is not into main runs: chosen from the diff, and every test whenever in doubt."""

import subprocess
from pathlib import Path

import pytest

from tools import ci_select

ROOT = Path(__file__).resolve().parents[1]
GUARDS = ["tests/test_guard_rule.py", "tests/test_guard_mutation.py"]


@pytest.fixture
def repo(tmp_path):
    files = {"scripts/prepush.sh": "x\nguards=(\n  tests/test_guard_rule.py\n)\ny\n",
             "src/moshpit/plain.py": "", "src/moshpit/orphan.py": "", "ui/src/App.tsx": "",
             "tests/test_guard_rule.py": "", "tests/test_guard_mutation.py": "", "tests/test_ui_one.py": "",
             "tests/test_plain.py": "from moshpit import plain\n", "tests/test_other.py": "",
             **{f"tests/test_rest{n}.py": "" for n in range(5)}}  # so that a choice is under half
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


@pytest.mark.parametrize(("changed", "extra"), [
    (["src/moshpit/plain.py"], ["tests/test_plain.py"]),
    (["README.md", "docs/x.md"], []),
    (["ui/src/App.tsx"], ["tests/test_ui_one.py"]),
    (["tests/test_other.py"], ["tests/test_other.py"]),
    (["ui/src/App.tsx", "src/moshpit/plain.py"], ["tests/test_plain.py", "tests/test_ui_one.py"]),
], ids=["a module", "docs only", "the ui", "a test", "both"])
def test_the_mapped_tests_and_the_guards_are_chosen(repo, changed, extra):
    assert ci_select.pick(repo, changed) == (sorted(GUARDS + extra), "")


# file -> what it imports: a test can be another test's helper
CHAIN = {"tests/test_base.py": "", "tests/test_uses.py": "from tests.test_base import x\n",
         "tests/test_far.py": "from tests import test_uses\n", "tests/test_ui_two.py": "import tests.test_ui_one\n",
         "tests/test_browser_page.py": "from tests.test_ui_one import browser\n"}


@pytest.mark.parametrize(("changed", "deleted", "chosen"), [
    ("tests/test_base.py", False, ["tests/test_base.py", "tests/test_far.py", "tests/test_uses.py"]),
    ("tests/test_base.py", True, ["tests/test_far.py", "tests/test_uses.py"]),
    ("ui/src/App.tsx", False, ["tests/test_browser_page.py", "tests/test_ui_one.py", "tests/test_ui_two.py"]),
], ids=["importers at every level", "a deleted test", "browser tests by what they import"])
def test_the_tests_that_import_a_chosen_test_file_are_chosen(repo, changed, deleted, chosen):
    for name, text in CHAIN.items():
        (repo / name).write_text(text)
    for n in range(12):
        (repo / "tests" / f"test_more{n}.py").write_text("")
    if deleted:
        (repo / changed).unlink()

    assert ci_select.pick(repo, [changed]) == (sorted(GUARDS + chosen), "")


def test_every_test_runs_when_a_helper_imports_the_changed_test(repo):
    (repo / "tests" / "helper.py").write_text("from tests.test_other import x\n")

    assert "tests/helper.py" in ci_select.pick(repo, ["tests/test_other.py"])[1]


def test_an_odd_file_name_never_reaches_the_shell(repo):
    (repo / "tests" / "test_a b.py").write_text("")

    files, why = ci_select.pick(repo, ["tests/test_a b.py"])

    assert files == [] and "oddly named" in why


def test_a_file_name_cannot_add_a_line_to_the_output(repo, tmp_path_factory, monkeypatch):
    out = tmp_path_factory.mktemp("out") / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(ci_select.select_tests, "changed_files", lambda *_: ["tests/a\nfiles=x.py"])

    assert ci_select.main(["--base", "b", "--repo", str(repo)]) == 0

    assert out.read_text().splitlines() == ["files=", "picked=all tests: tests/a files=x.py changed",
                                            "one_job=false"]


@pytest.mark.parametrize("path", [
    ".github/workflows/tests.yml", ".python-version", "pyproject.toml", "uv.lock", "tests/conftest.py", "scripts/test.sh",
    "tools/ci_select.py", "tools/select_tests.py", "tests/git_isolation.py", "tests/data/sample.json",
    "src/moshpit/orphan.py"])
def test_every_test_runs(repo, path):
    files, why = ci_select.pick(repo, ["src/moshpit/plain.py", path])

    assert files == [] and path in why


@pytest.mark.parametrize(("changed", "whole"), [(3, False), (4, True)], ids=["half", "more than half"])
def test_a_choice_over_half_of_the_test_files_runs_everything(repo, changed, whole):
    # 2 guards and the changed tests, out of 10 test files
    files, why = ci_select.pick(repo, [f"tests/test_rest{n}.py" for n in range(changed)])

    assert bool(why) is whole and len(files) == (0 if whole else 5)


def test_every_test_runs_when_nothing_changed_or_a_guard_is_gone(repo):
    assert ci_select.pick(repo, [])[1]
    (repo / "tests" / "test_guard_rule.py").unlink()
    assert ci_select.pick(repo, ["src/moshpit/plain.py"])[0] == []


@pytest.mark.parametrize("pattern", ci_select.RUNS_ALL)
def test_every_entry_of_the_list_matches_a_file_of_the_repo(pattern):
    # In a CI container the checkout has another owner than the test user, and the test HOME has no safe.directory.
    tracked = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "ls-files"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
    assert any(ci_select.fnmatch.fnmatchcase(path, pattern) for path in tracked.splitlines())


def test_the_guard_list_is_the_prepush_one_and_the_slow_one():
    listed = ci_select.guards(ROOT)

    assert {"tests/test_project_command_guard.py", "tests/test_process_import_guard.py",
            "tests/test_guard_mutation.py"} <= set(listed)
    assert all((ROOT / name).is_file() for name in listed)


@pytest.mark.parametrize(("count", "one_job"), [(80, "true"), (81, "false")], ids=["at the limit", "over it"])
def test_a_choice_over_the_limit_is_split(repo, tmp_path_factory, monkeypatch, count, one_job):
    chosen = [f"tests/test_n{n}.py" for n in range(count)]
    monkeypatch.setattr(ci_select.select_tests, "changed_files", lambda *_: ["x"])
    monkeypatch.setattr(ci_select, "pick", lambda *_: (chosen, ""))
    out = tmp_path_factory.mktemp("out") / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert ci_select.main(["--base", "b", "--repo", str(repo)]) == 0

    assert out.read_text().splitlines()[-1] == f"one_job={one_job}"


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.mark.parametrize(("base", "files", "said", "one_job"), [
    ("base", " ".join(sorted(["tests/test_plain.py", *GUARDS])), "selected tests only: 3 of 10 test files", "true"),
    ("no-such-ref", "", "all tests: the choice failed: RuntimeError", "false")],
    ids=["from the diff", "it cannot be made"])
def test_the_job_gets_the_files_and_one_line_that_says_what_runs(repo, tmp_path_factory, monkeypatch, base, files,
                                                                 said, one_job):
    git(repo, "init", "-q", "-b", "base")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "one")
    git(repo, "switch", "-qc", "change")
    (repo / "src" / "moshpit" / "plain.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "two")
    out = tmp_path_factory.mktemp("out")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(out / "summary"))

    assert ci_select.main(["--base", base, "--repo", str(repo)]) == 0

    assert (out / "output").read_text() == f"files={files}\npicked={said}\none_job={one_job}\n"
    assert (out / "summary").read_text() == said + "\n"


@pytest.mark.parametrize(("changed", "docs"), [
    (["docs/a.md"], True), (["docs/a.md", "docs/img/b.png"], True), ([], False), (["README.md"], False),
    (["docs/a.md", "src/moshpit/plain.py"], False), (["DOCS/a.md"], False), (["ui/docs/a.md"], False),
    (["src/moshpit/template/default/roles/lead.md"], False), ([".claude/skills/s/SKILL.md"], False),
    ([".github/workflows/tests.yml"], False), (["docs/AGENTS.md"], False), (["docs/x/CLAUDE.md"], False),
    (["docs/s/SKILL.md"], False), (["docs/.claude/rules/r.md"], False), (["docs/tool.py"], False),
    (["docs/x.pyi"], False), (["docs/x.ipynb"], False), (["docs/ruff.toml"], False), (["docs/pyproject.toml"], False),
    (["docs/no-suffix"], False),
], ids=["a text", "a text and a picture", "nothing found", "a root file", "docs and code", "another case",
        "a nested docs folder", "a role text", "a skill", "a workflow", "agent notes", "agent notes below",
        "a skill under docs", "a settings folder", "code under docs", "a stub", "a notebook", "linter settings",
        "a project file", "no suffix"])
def test_only_plain_files_under_docs_count_as_docs(changed, docs):
    assert ci_select.docs_only(changed) is docs


@pytest.mark.parametrize(("base", "path", "said"), [
    ("base", "docs/new.md", "true"), ("base", "src/moshpit/plain.py", "false"), ("base", "moved", "false"),
    ("no-such-ref", "docs/new.md", "false"), ("base", "link", "false"), ("base", "submodule", "false"),
    ("base", "a deleted link", "false"), ("base", "a hidden submodule moved", "false")],
    ids=["docs", "code", "code moved into docs", "no diff", "a link", "a submodule", "a deleted link",
         "a submodule git is told to ignore"])
def test_the_job_is_told_whether_only_docs_changed(repo, tmp_path_factory, monkeypatch, base, path, said):
    git(repo, "init", "-q", "-b", "base")
    (repo / "docs").mkdir()
    if path == "a deleted link":
        (repo / "docs" / "link.md").symlink_to("../src/moshpit/plain.py")
    elif path == "a hidden submodule moved":
        (repo / ".gitmodules").write_text('[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n')
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lib")
        (repo / "lib").mkdir()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "one")
    git(repo, "switch", "-qc", "change")
    if path == "a deleted link":
        (repo / "docs" / "link.md").unlink()
    elif path == "a hidden submodule moved":  # with a text beside it, which alone would count as docs
        git(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},lib")
        (repo / "docs" / "new.md").write_text("text\n")
    elif path == "moved":
        git(repo, "mv", "src/moshpit/plain.py", "docs/plain.md")
    elif path == "link":
        (repo / "docs" / "link.md").symlink_to("../src/moshpit/plain.py")
    elif path == "submodule":  # named like a text, so that only its mode tells
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},docs/sub.md")
        (repo / "docs" / "sub.md").mkdir()
    else:
        (repo / path).write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "two")
    out = tmp_path_factory.mktemp("out") / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert ci_select.main(["--base", base, "--repo", str(repo), "--docs-only"]) == 0

    assert out.read_text() == f"docs_only={said}\n"
