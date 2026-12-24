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


@pytest.mark.parametrize("path", [
    ".github/workflows/tests.yml", "pyproject.toml", "uv.lock", "tests/conftest.py", "scripts/test.sh",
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
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert any(ci_select.fnmatch.fnmatchcase(path, pattern) for path in tracked.splitlines())


def test_the_guard_list_is_the_prepush_one_and_the_slow_one():
    listed = ci_select.guards(ROOT)

    assert {"tests/test_project_command_guard.py", "tests/test_process_import_guard.py",
            "tests/test_guard_mutation.py"} <= set(listed)
    assert all((ROOT / name).is_file() for name in listed)


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.mark.parametrize(("base", "files", "said"), [
    ("base", " ".join(sorted(["tests/test_plain.py", *GUARDS])), "selected tests only: 3 of 10 test files"),
    ("no-such-ref", "", "all tests: the choice failed: RuntimeError")], ids=["from the diff", "it cannot be made"])
def test_the_job_gets_the_files_and_one_line_that_says_what_runs(repo, tmp_path_factory, monkeypatch, base, files,
                                                                 said):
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

    assert (out / "output").read_text() == f"files={files}\npicked={said}\n"
    assert (out / "summary").read_text() == said + "\n"
