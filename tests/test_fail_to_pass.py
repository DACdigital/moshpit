"""The fail-to-pass tool on a tiny repo: a base commit on main and a head commit on a branch."""

import pytest

from tests.conftest import run_git
from tools import fail_to_pass

CONFTEST = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent / 'src'))\n"
BASE_SRC = "def add(a, b):\n    return a\n"  # the bug: b is ignored
FIXED_SRC = "def add(a, b):\n    return a + b\n"
OLD_TEST = "from calc import add\n\n\ndef test_old():\n    assert add(1, 0) == 1\n"
GOOD = "\n\ndef test_good():\n    assert add(1, 2) == 3\n"  # fails on the buggy base
BAD = "\n\ndef test_bad():\n    assert add(2, 0) == 2\n"  # passes on both: does not pin the fix


def write(repo, files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    r = tmp_path / "r"
    r.mkdir()
    run_git(r, "init", "-q", "-b", "main")
    write(r, {"conftest.py": CONFTEST, "src/calc.py": BASE_SRC, "tests/__init__.py": "",
              "tests/test_calc.py": OLD_TEST, "docs/a.md": "a\n"})
    run_git(r, "add", ".")
    run_git(r, "commit", "-q", "-m", "base")
    run_git(r, "checkout", "-q", "-b", "pr")
    return r


def commit(repo, files):
    write(repo, files)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "head")


def check(repo, capsys, body=None, tmp_path=None):
    args = ["--repo", str(repo), "--base", "main"]
    if body is not None:
        f = repo.parent / "body.md"
        f.write_text(body)
        args += ["--pr-body-file", str(f)]
    code = fail_to_pass.main(args)
    return code, capsys.readouterr().out


def test_a_test_that_fails_on_base_and_passes_on_head_is_good(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    code, out = check(repo, capsys)
    assert code == 0
    assert "| `tests/test_calc.py::test_good` | failed (good) | passed |" in out
    assert "test_old" not in out  # unchanged tests are not checked


def test_a_test_that_passes_on_base_is_suspect_and_fails_the_check(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    code, out = check(repo, capsys)
    assert code == 1
    assert "| `tests/test_calc.py::test_bad` | PASSED (suspect) | passed |" in out
    assert "**Suspect:** `tests/test_calc.py::test_bad`" in out
    assert "test_good` | failed (good)" in out


def test_an_exemption_in_the_pr_body_lets_it_pass_and_is_shown_with_its_reason(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    body = "Fixes add.\n\nfail-to-pass exempt: tests/test_calc.py::test_bad: characterisation of a case that already worked\n"
    code, out = check(repo, capsys, body)
    assert code == 0
    assert "- Exempt: `tests/test_calc.py::test_bad`: characterisation of a case that already worked" in out
    assert "Suspect" not in out


def test_an_exemption_without_a_reason_does_not_count(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    code, out = check(repo, capsys, "fail-to-pass exempt: tests/test_calc.py::test_bad:\n")
    assert code == 1


def test_a_changed_test_is_checked_but_a_comment_only_change_is_not(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC,
                  "tests/test_calc.py": OLD_TEST.replace("add(1, 0) == 1", "add(1, 2) == 3  # now pins the sum")})
    code, out = check(repo, capsys)
    assert code == 0 and "`tests/test_calc.py::test_old` | failed (good)" in out
    assert fail_to_pass.test_functions("def test_a():\n    x = 1\n") == fail_to_pass.test_functions(
        "def test_a():\n    x = 1  # same\n")


def test_a_docs_only_change_is_exempt(repo, capsys):
    commit(repo, {"docs/a.md": "changed\n"})
    code, out = check(repo, capsys)
    assert code == 0 and "Result: exempt" in out


def test_a_test_only_change_is_exempt(repo, capsys):
    commit(repo, {"tests/test_calc.py": OLD_TEST + BAD})
    code, out = check(repo, capsys)
    assert code == 0 and "Result: exempt" in out


def test_source_change_without_a_test_is_reported_not_failed(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC})
    code, out = check(repo, capsys)
    assert code == 0 and "no test was added or changed" in out


def test_a_test_that_needs_a_new_name_fails_by_import_and_is_listed_for_the_reviewer(repo, capsys):
    new_test = "\n\ndef test_sub():\n    from calc import sub\n    assert sub(3, 1) == 2\n"
    commit(repo, {"src/calc.py": FIXED_SRC + "\n\ndef sub(a, b):\n    return a - b\n",
                  "tests/test_calc.py": OLD_TEST + "from calc import sub\n" + new_test})
    code, out = check(repo, capsys)
    assert code == 0
    assert "fails by import (look)" in out and "A reviewer must look" in out


def test_a_test_that_fails_on_head_fails_the_check(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + "\n\ndef test_wrong():\n    assert add(1, 1) == 3\n"})
    code, out = check(repo, capsys)
    assert code == 1 and "**Fails on head:** `tests/test_calc.py::test_wrong`" in out


def test_exemption_lines_are_parsed_by_test_id_and_reason():
    body = "x\nfail-to-pass exempt: tests/a.py::TestC::test_x: why: because\n  fail-to-pass exempt: tests/b.py::t:   ok  \n"
    assert fail_to_pass.exemptions(body) == {"tests/a.py::TestC::test_x": "why: because", "tests/b.py::t": "ok"}
