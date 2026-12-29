"""The guard-mutation tool on a tiny repo: a base commit on main, a head commit on a branch that adds guards.

Every row runs the real tool: it copies the repo, removes one added guard at a time, and runs the related tests
through scripts/test.sh. What a user sees is the report lines and the exit code.
"""

import dataclasses
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import run_git
from tests.waiting import until
from tools import guard_mutation

REAL_TEST_SH = Path(__file__).resolve().parent.parent / "scripts" / "test.sh"
CONFTEST = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent / 'src'))\n"
PYPROJECT = '[project]\nname = "calc"\nversion = "0"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
BASE_SRC = "def div(a, b):\n    return a / b\n"

ONE_GUARD = 'def div(a, b):\n    if b == 0:\n        raise ValueError("b is zero")\n    return a / b\n'
# line 2 is the tested guard, line 8 the guard no test notices
TWO_GUARDS = ONE_GUARD + '\n\ndef half(a):\n    assert a >= 0, "negative"\n    return a / 2\n'
TEST_DIV = (
    "import pytest\nfrom calc import div, half\n\n\n"
    "def test_div_by_zero():\n    with pytest.raises(ValueError):\n        div(1, 0)\n\n\n"
    "def test_div():\n    assert div(4, 2) == 2\n    assert half(4) == 2\n"
)
TEST_BASE = "from calc import div\n\n\ndef test_old():\n    assert div(4, 2) == 2\n"
RETURN_GUARD = BASE_SRC + "\n\ndef clamp(a):\n    if a < 0:\n        return 0\n    return a\n"  # line 8


def write(repo, files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)


def make_repo(tmp_path, base_files=None):
    r = tmp_path / "r"
    r.mkdir()
    run_git(r, "init", "-q", "-b", "main")
    write(r, {"conftest.py": CONFTEST, "pyproject.toml": PYPROJECT, "src/calc.py": BASE_SRC, "tests/__init__.py": "",
              "tests/test_calc.py": TEST_BASE, "docs/a.md": "a\n", **(base_files or {})})
    (r / "scripts").mkdir()
    shutil.copy(REAL_TEST_SH, r / "scripts" / "test.sh")
    (r / "scripts" / "test.sh").chmod(stat.S_IRWXU)
    run_git(r, "add", ".")
    run_git(r, "commit", "-q", "-m", "base")
    run_git(r, "checkout", "-q", "-b", "pr")
    return r


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("PREPUSH_TMP_BASE", str(tmp_path))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return make_repo(tmp_path)


def commit(repo, files):
    write(repo, files)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "head")


def check(repo, capsys, *extra, body=None):
    args = ["--repo", str(repo), "--base", "main", *extra]
    if body is not None:
        f = repo.parent / "body.md"
        f.write_text(body)
        args += ["--pr-body-file", str(f)]
    code = guard_mutation.main(args)
    return code, capsys.readouterr().out


def lines_of(out, word):
    return [ln for ln in out.splitlines() if ln.startswith(f"guard-mutation: {word} ")]


def test_a_worker_count_in_the_environment_does_not_hide_a_caught_guard(repo, capsys, monkeypatch):
    monkeypatch.setenv("TEST_SH_WORKERS", "2")
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})

    code, out = check(repo, capsys)

    assert [ln.split()[2] for ln in lines_of(out, "caught")] == ["src/calc.py:2"], out
    assert code == 1, out  # the other guard still survives


TABLE = [
    # id, head files, guards reported as surviving, exit code
    ("a guard with a test is not reported",
     {"src/calc.py": ONE_GUARD, "tests/test_calc.py": TEST_DIV.replace(", half", "").replace("    assert half(4) == 2\n", "")},
     [], 0),
    ("an assert no test notices is reported",
     {"src/calc.py": BASE_SRC + '\n\ndef half(a):\n    assert a >= 0, "negative"\n    return a / 2\n',
      "tests/test_calc.py": TEST_BASE.replace("import div", "import div, half") + "    assert half(4) == 2\n"},
     ["src/calc.py:6"], 1),
    ("two guards in one file, only one has a test: exactly one is reported",
     {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV},
     ["src/calc.py:8"], 1),
    ("an if-return guard no test notices is reported",
     {"src/calc.py": RETURN_GUARD, "tests/test_calc.py": TEST_BASE},
     ["src/calc.py:6"], 1),
    ("a guard in a new file that no test names is reported as having no test",
     {"src/other.py": "def f(x):\n    if x is None:\n        raise ValueError('x')\n    return x\n"},
     ["src/other.py:2"], 1),
]


@pytest.mark.parametrize("files,reported,code", [row[1:] for row in TABLE], ids=[row[0] for row in TABLE])
def test_the_report_lists_exactly_the_guards_no_test_notices(repo, capsys, files, reported, code):
    commit(repo, files)
    got_code, out = check(repo, capsys)
    survivors = lines_of(out, "SURVIVED") + lines_of(out, "NO TEST")
    assert got_code == code, out
    assert len(survivors) == len(reported), out
    for where in reported:
        assert any(f" {where} " in ln for ln in survivors), out


def test_a_tested_guard_is_reported_as_caught_and_the_run_passes(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    _, out = check(repo, capsys)
    assert "guard-mutation: caught src/calc.py:2 " in out
    assert "guard-mutation: SURVIVED src/calc.py:8 " in out


def test_a_guard_the_branch_did_not_add_is_not_checked(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PREPUSH_TMP_BASE", str(tmp_path))
    r = make_repo(tmp_path, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    commit(r, {"src/calc.py": TWO_GUARDS + "\n\nVALUE = 1\n"})
    code, out = check(r, capsys)
    assert code == 0
    assert "no guard added" in out
    assert not lines_of(out, "caught") and not lines_of(out, "SURVIVED")


def test_a_docs_only_branch_has_nothing_to_check(repo, capsys):
    commit(repo, {"docs/a.md": "b\n"})
    code, out = check(repo, capsys)
    assert code == 0 and "no guard added" in out


def test_the_worktree_is_untouched_and_the_scratch_copy_is_removed(repo, tmp_path, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    before = (repo / "src" / "calc.py").read_text()
    check(repo, capsys)
    assert (repo / "src" / "calc.py").read_text() == before
    assert run_git(repo, "status", "--porcelain") == ""
    assert not list(tmp_path.glob("mpt-*"))


def test_an_uncommitted_guard_is_checked_too(repo, capsys):
    commit(repo, {"docs/a.md": "b\n"})
    write(repo,{"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    code, out = check(repo, capsys)
    assert code == 1 and "SURVIVED src/calc.py:8 " in out


def test_over_the_mutant_cap_the_rest_is_named_and_the_run_is_not_a_pass(repo, capsys):
    src = "".join(f"def f{n}(a):\n    assert a != {n}\n    return a\n\n\n" for n in range(3))
    tests = "import pytest\nfrom calc import f0, f1, f2\n\n\n" + "".join(
        f"def test_f{n}():\n    with pytest.raises(AssertionError):\n        f{n}({n})\n\n\n" for n in range(3))
    commit(repo, {"src/calc.py": src, "tests/test_calc.py": tests})
    code, out = check(repo, capsys, "--max-mutants", "2")
    assert code == 3, out
    assert len(lines_of(out, "caught")) == 2
    assert len(lines_of(out, "not checked (cap of 2 mutants)")) == 1
    assert "INCOMPLETE" in out and "PASS" not in out
    assert "need a look by hand" in out and "CI does not" not in out  # CI runs this check itself


def test_the_parts_take_each_guard_once_and_one_survivor_makes_its_part_red(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})

    first, second = check(repo, capsys, "--part", "1/2"), check(repo, capsys, "--part", "2/2")

    assert first[0] == 0 and [ln.split()[2] for ln in lines_of(first[1], "caught")] == ["src/calc.py:2"], first[1]
    assert not lines_of(first[1], "SURVIVED"), first[1]
    assert second[0] == 1 and [ln.split()[2] for ln in lines_of(second[1], "SURVIVED")] == ["src/calc.py:8"], second[1]
    assert not lines_of(second[1], "caught"), second[1]


SKIPPED = '\n\n@pytest.mark.skip(reason="not here")\ndef test_later():\n    pass\n'


def settled(out):
    """The progress lines as (what was settled, tests run), their form checked."""
    found = [ln for ln in out.splitlines() if ln.startswith("settled: ")]
    rows = [re.fullmatch(r"settled: (.+), \d+ s, (\d+) tests", ln) for ln in found]
    assert all(rows), found
    return [(m[1], int(m[2])) for m in rows]


def test_each_guard_gets_one_line_with_its_tests_as_soon_as_it_is_settled(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV + SKIPPED})

    code, out = check(repo, capsys)

    # caught: the first test fails. survived: the changed tests, then the file; a skipped test did not run
    assert code == 1 and settled(out) == [("caught src/calc.py:2", 1), ("SURVIVED src/calc.py:8", 4)], out
    lines = out.splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith("settled: "):  # right after the report line of the same guard
            word, where = ln.split(",")[0].removeprefix("settled: ").rsplit(" ", 1)
            assert lines[i - 1].startswith(f"guard-mutation: {word} {where} "), out
    assert lines[-1].startswith("guard-mutation: FAIL ")


@pytest.mark.parametrize("extra, word", [(("--max-mutants", "1"), "not checked (cap of 1 mutants)"),
                                         (("--max-seconds", "0"), "not checked (time cap)")], ids=["cap", "time"])
def test_a_guard_that_was_not_run_gets_a_line_with_no_tests(repo, capsys, extra, word):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})

    _, out = check(repo, capsys, *extra)

    assert settled(out)[-1] == (f"{word} src/calc.py:8", 0), out


# hangs, after saying so, only while the guard is gone: the unchanged copy runs this test too, earlier
HANGS_WITHOUT_THE_GUARD = (
    "import os\nimport threading\nfrom pathlib import Path\n\nimport loop\n\n\n"
    "def test_negative():\n    if 'raise' not in Path(loop.__file__).read_text():\n"
    "        Path({pid!r}).write_text(str(os.getpid()))\n        threading.Event().wait()\n"
)


def test_a_killed_run_has_already_written_the_guards_it_settled(repo, tmp_path):
    pid = tmp_path / "pid"
    test_calc = "import pytest\nfrom calc import div\n\n\ndef test_zero():\n    with pytest.raises(ValueError):\n        div(1, 0)\n"
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_calc.py": test_calc,
                  "src/loop.py": COUNT_DOWN, "tests/test_loop.py": HANGS_WITHOUT_THE_GUARD.format(pid=str(pid))})
    log = tmp_path / "log"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    with log.open("wb") as out:  # a file, as in CI: not flushed means not written
        tool = subprocess.Popen(
            [sys.executable, "-m", "tools.guard_mutation", "--repo", str(repo), "--base", "main"], env=env,
            cwd=REAL_TEST_SH.parent.parent, stdout=out, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        until(lambda: pid.exists() and pid.read_text(), "the run without the second guard has started")

        tool.kill()
        tool.wait(timeout=30)

        assert [what for what, _ in settled(log.read_text())] == ["caught src/calc.py:2"], log.read_text()
    finally:
        if tool.poll() is None:
            tool.kill()
        if pid.exists() and pid.read_text() and alive(int(pid.read_text())):
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("value", ["0/2", "3/2", "1", "a/b", "1/0"])
def test_a_part_that_does_not_exist_is_an_error_and_not_a_pass(repo, capsys, value):
    commit(repo, {"src/calc.py": ONE_GUARD})

    code, out = check(repo, capsys, "--part", value)

    assert code == 2 and "PASS" not in out, out


NESTED = (
    "class Ledger:\n"                                   # 1
    "    def _check(self, n):\n"                        # 2
    "        if n < 0:\n"                               # 3
    "            raise ValueError\n"                    # 4
    "\n"
    "    def _add(self, n):\n"
    "        self._check(n)\n"
    "\n"
    "    def post(self, n):\n"
    "        self._add(n)\n"
    "\n"
    "    def other(self):\n"
    "        pass\n"
)


def test_a_private_function_is_named_with_those_that_lead_to_it():
    assert guard_mutation.names_near(NESTED, 3) == {"Ledger", "_check", "_add", "post"}


def test_a_dunder_method_is_named_by_its_class_alone():
    source = "class Ledger:\n    def __init__(self, n):\n        assert n\n"

    assert guard_mutation.names_near(source, 3) == {"Ledger"}


FILES = {"both": "Ledger().post(1)", "none": "reposted()", "often": "post(); post()", "once": "post()", "spare": "x",
         "zlate": "post()"}


@pytest.mark.parametrize(("cap", "names", "expected"), [
    (3, {"post", "Ledger"}, ["both", "often", "once"]),
    (3, {"Ledger"}, ["both", "none", "often"]),
    (6, {"reposted"}, ["both", "none", "often", "once", "spare", "zlate"]),
    (7, {"reposted"}, ["both", "none", "often", "once", "spare", "zlate"]),
    (3, {"nowhere"}, ["both", "none", "often", "once", "spare", "zlate"]),
    (3, set(), ["both", "none", "often", "once", "spare", "zlate"]),
], ids=["ranked and cut", "few name it: filled up to the cap", "as many as the cap", "fewer than the cap",
        "no file mentions any", "no name"])
def test_only_a_wide_list_is_cut_and_those_that_mention_the_guard_come_first(monkeypatch, cap, names, expected):
    monkeypatch.setattr(guard_mutation, "FAR_CAP", cap)

    assert guard_mutation.narrow(sorted(FILES), names, FILES.__getitem__) == expected


@pytest.mark.parametrize(("names", "expected"), [
    ({"post", "Ledger"}, ["both", "often", "once", "zlate", "none", "spare"]),
    ({"nowhere"}, ["both", "none", "often", "once", "spare", "zlate"]),
], ids=["those that mention the guard first", "no file mentions any"])
def test_with_all_files_nothing_is_cut_and_the_likeliest_still_come_first(monkeypatch, names, expected):
    monkeypatch.setattr(guard_mutation, "FAR_CAP", 1)

    assert guard_mutation.narrow(sorted(FILES), names, FILES.__getitem__, all_files=True) == expected


@pytest.mark.parametrize(("cap", "all_files", "exempt", "word", "code"), [
    (1, "", False, "not checked (files left out)", 3),
    (1, "", True, "exempt", 0),
    (2, "", False, "SURVIVED", 1),
    (1, "1", False, "SURVIVED", 1),
], ids=["cut", "cut and exempt", "every file ran", "cut lifted for the night run"])
def test_a_guard_is_not_called_survived_while_files_were_left_out(repo, capsys, monkeypatch, cap, all_files, exempt,
                                                                  word, code):
    monkeypatch.setattr(guard_mutation, "FAR_CAP", cap)
    monkeypatch.setenv("GUARD_MUTATION_ALL_FILES", all_files)
    idle = "from calc import div\n\n\ndef test_{0}():\n    assert div(4, 2) == 2\n"
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_one.py": idle.format("one"),
                  "tests/test_two.py": idle.format("two")})
    run_git(repo, "branch", "-f", "main", "HEAD")  # the tests are not the branch's own
    run_git(repo, "rm", "-q", "tests/test_calc.py")
    commit(repo, {"src/calc.py": ONE_GUARD.replace('"b is zero"', '"zero"')})
    body = 'guard-mutation exempt: src/calc.py: if b == 0: raise ValueError("zero"): reason' if exempt else None

    got, out = check(repo, capsys, body=body)

    line, = lines_of(out, word)
    assert got == code and ("1 of the 2 further test files" in line) is (word.startswith("not")), out
    if word.startswith("not"):
        assert "name that test in the exemption line" in line
        assert "guard-mutation exempt: <file>: <guard text>: <reason>" in lines_of(out, "INCOMPLETE")[0]


def test_without_time_left_nothing_runs_and_every_guard_is_named(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    code, out = check(repo, capsys, "--max-seconds", "0")
    assert code == 3, out
    assert len(lines_of(out, "not checked (time cap)")) == 2
    assert not lines_of(out, "caught") and "PASS" not in out


def test_a_file_that_does_not_parse_is_cannot_mutate_not_tested(repo, capsys):
    commit(repo, {"src/broken.py": "def f(:\n    raise ValueError('x')\n"})
    code, out = check(repo, capsys)
    assert code == 3, out
    assert "guard-mutation: cannot mutate src/broken.py: does not parse" in out
    assert not lines_of(out, "caught") and "PASS" not in out


def test_a_file_that_is_not_utf8_is_cannot_mutate_not_tested(repo, capsys):
    commit(repo, {"src/latin.py": b"# \xe9\ndef f(x):\n    if x:\n        raise ValueError\n"})
    code, out = check(repo, capsys)
    assert code == 3, out
    assert "guard-mutation: cannot mutate src/latin.py: not UTF-8" in out


def test_tests_that_fail_in_the_copy_without_any_change_do_not_count_as_catching(repo, capsys):
    needs_git = TEST_DIV + "\n\ndef test_git():\n    assert (Path(__file__).parent.parent / '.git').exists()\n"
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": "from pathlib import Path\n" + needs_git})
    code, out = check(repo, capsys)
    assert code == 3, out
    # line 8 is "caught" only by test_git, which fails with or without it; line 2 has a real test
    assert "cannot mutate src/calc.py:8 " in out and "tests fail in the copy before any change: tests/test_calc.py::test_git" in out
    assert [ln.split()[2] for ln in lines_of(out, "caught")] == ["src/calc.py:2"], out


def test_a_module_that_does_not_resolve_into_the_copy_stops_with_environment(repo, capsys):
    commit(repo, {"src/sys.py": "def f(x):\n    if x:\n        raise ValueError\n"})
    code, out = check(repo, capsys)
    assert code == 3, out
    assert "guard-mutation: cannot mutate src/sys.py:2 " in out and ": environment" in out
    assert not lines_of(out, "caught") and "PASS" not in out


def test_an_exemption_with_a_reason_passes_and_is_shown(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    body = 'Adds half.\n\nguard-mutation exempt: src/calc.py: assert a >= 0, "negative": the caller checks the sign\n'
    code, out = check(repo, capsys, body=body)
    assert code == 0, out
    assert "guard-mutation: exempt src/calc.py:8 " in out and "the caller checks the sign" in out
    assert "SURVIVED" not in out


@pytest.mark.parametrize("body", [
    'guard-mutation exempt: src/calc.py: assert a >= 0, "negative":\n',
    'guard-mutation exempt: src/calc.py: assert a >= 0, "negative"\n',
    "guard-mutation exempt: src/calc.py: some other guard: a reason\n",
    'guard-mutation exempt: src/other.py: assert a >= 0, "negative": a reason\n',
], ids=["no reason", "no colon", "other text", "other file"])
def test_an_exemption_that_does_not_match_or_has_no_reason_does_not_count(repo, capsys, body):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    code, out = check(repo, capsys, body=body)
    assert code == 1 and "SURVIVED src/calc.py:8 " in out


def test_a_missing_body_file_is_an_error_without_a_path(repo, capsys):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    code = guard_mutation.main(["--repo", str(repo), "--base", "main", "--pr-body-file", str(repo.parent / "nope.md")])
    err = capsys.readouterr().err
    assert code == 2 and "pull request body" in err and str(repo.parent) not in err


def test_a_bad_base_is_an_error(repo, capsys):
    code = guard_mutation.main(["--repo", str(repo), "--base", "no-such-ref"])
    assert code == 2 and "guard-mutation:" in capsys.readouterr().err


def guards_of(source, lines=None):
    tree_lines = lines if lines is not None else set(range(1, source.count("\n") + 2))
    return guard_mutation.find_guards("src/x.py", source, tree_lines)


def test_a_removal_that_does_not_parse_or_does_not_match_is_none():
    source = "def f(x):\n    if x:\n        raise ValueError\n"
    (guard,) = guards_of(source)
    assert guard_mutation.mutate(source, guard) == "def f(x):\n    if x:\n        pass\n"
    assert guard_mutation.mutate(source, dataclasses.replace(guard, old="not what is there")) is None
    paren = guard_mutation.Guard(path="src/x.py", line=1, text="x", start=5, end=6, old="(")
    assert guard_mutation.mutate(source, paren) is None  # "def fpassx):" does not parse


@pytest.mark.parametrize("source,found", [
    ("def f(x):\n    raise ValueError\n", ["raise ValueError"]),
    ("def f(x):\n    assert x, 'm'\n", ["assert x, 'm'"]),
    ("def f(x):\n    if x < 0:\n        return 0\n", ["if x < 0: return 0"]),
    ("def f(x):\n    if x < 0: raise ValueError\n", ["if x < 0: raise ValueError"]),
    ("def f(x):\n    if x:\n        y = 1\n        raise ValueError\n", ["raise ValueError"]),
    ("def f(x):\n    if x:\n        y = 1\n    return y\n", []),
    ("def f(x):\n    if x:\n        return 1\n    else:\n        return 2\n", []),
    ("def f(x):\n    y = x or None\n    return y\n", []),
], ids=["raise", "assert", "if-return", "inline if-raise", "raise in a longer body", "plain if", "if with else", "no guard"])
def test_what_counts_as_a_guard_line(source, found):
    assert [g.text for g in guards_of(source)] == found


def test_only_added_lines_count_as_guards():
    source = "def f(x):\n    assert x\n    raise ValueError\n"
    assert [g.line for g in guards_of(source, {3})] == [3]
    assert [g.line for g in guards_of(source, {1})] == []


def test_line_separators_python_does_not_use_do_not_move_the_removal():
    source = "x = '\x0c'\n\x0cdef f(x):\r\n    assert x\r\n"
    (guard,) = guards_of(source)
    assert guard_mutation.mutate(source, guard) == "x = '\x0c'\n\x0cdef f(x):\r\n    pass\r\n"


def test_the_scratch_environment_is_isolated_from_a_caller_pythonpath(repo, capsys, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    code, out = check(repo, capsys)
    assert code == 1 and "SURVIVED src/calc.py:8 " in out
    assert os.environ["PYTHONPATH"] == str(repo / "src")


# --- the user's git settings must not decide what counts as added -----------------------------------------------

UNTESTED = {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV}


@pytest.mark.parametrize("config", [
    [("color.diff", "always")],
    [("color.ui", "always")],
    [("diff.external", "true")],
    [("diff.noprefix", "true"), ("diff.mnemonicprefix", "true")],
    [("diff.upper.textconv", "tr a-z A-Z <"), ("core.attributesfile", "{repo}/../attrs")],
], ids=["color.diff", "color.ui", "diff.external", "prefixes", "textconv"])
def test_git_diff_settings_do_not_hide_an_added_guard(repo, capsys, config):
    (repo.parent / "attrs").write_text("*.py diff=upper\n")
    for key, value in config:
        run_git(repo, "config", key, value.format(repo=repo))
    commit(repo, UNTESTED)

    code, out = check(repo, capsys)

    assert code == 1 and "SURVIVED src/calc.py:8 " in out, out


def test_an_external_diff_in_the_environment_does_not_hide_an_added_guard(repo, capsys, monkeypatch):
    commit(repo, UNTESTED)
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "true")

    code, out = check(repo, capsys)

    assert code == 1 and "SURVIVED src/calc.py:8 " in out, out


# --- a renamed file only adds the lines that changed ------------------------------------------------------------

def _guarded_base(tmp_path):
    return make_repo(tmp_path, {"src/calc.py": ONE_GUARD})


def _move(r, how):
    if how == "not staged":
        (r / "src" / "calc.py").rename(r / "src" / "sums.py")
        return
    run_git(r, "mv", "src/calc.py", "src/sums.py")
    if how == "committed":
        run_git(r, "commit", "-q", "-m", "move")


@pytest.mark.parametrize("how", ["committed", "staged only", "not staged"])
def test_a_moved_file_does_not_count_its_old_guards_as_added(tmp_path, capsys, how):
    r = _guarded_base(tmp_path)
    _move(r, how)

    code, out = check(r, capsys)

    assert code == 0 and "no guard added" in out, out


@pytest.mark.parametrize("how", ["committed", "not staged"])
def test_a_guard_added_to_a_moved_file_is_the_only_one_reported(tmp_path, capsys, how):
    r = _guarded_base(tmp_path)
    run_git(r, "config", "diff.renames", "false")
    _move(r, "not staged")
    write(r, {"src/sums.py": TWO_GUARDS})
    if how == "committed":
        run_git(r, "add", "-A")
        run_git(r, "commit", "-q", "-m", "move and add")

    code, out = check(r, capsys)

    assert code == 1, out
    (named,) = [ln for ln in out.splitlines() if ln.startswith("guard-mutation: ") and " src/sums.py:" in ln]
    assert " src/sums.py:8 " in named, out


# --- every refusal and every limit of the tool itself -----------------------------------------------------------

def _symlinked_file(r):
    write(r, {"elsewhere.py": "def f(x):\n    raise ValueError\n"})
    (r / "src" / "link.py").symlink_to("../elsewhere.py")


def _symlinked_folder(r):
    write(r, {"src/pkg/mod.py": "x = 1\n"})
    run_git(r, "add", ".")
    (r / "src" / "pkg").rename(r / "real_pkg")
    write(r, {"real_pkg/mod.py": "def f(x):\n    raise ValueError\n"})
    (r / "src" / "pkg").symlink_to(r / "real_pkg")


def _odd_name(r):
    with open(os.fsencode(r / "src") + b"/bad\xff.py", "wb") as f:
        f.write(b"def f(x):\n    raise ValueError\n")


@pytest.mark.parametrize("make,named", [
    (_symlinked_file, "src/link.py: not a regular file"),
    (_symlinked_folder, "src/pkg/mod.py: not a regular file"),
], ids=["symlinked file", "symlinked folder"])
def test_a_source_file_the_tool_will_not_touch_is_named_and_the_run_is_not_a_pass(repo, capsys, make, named):
    make(repo)

    code, out = check(repo, capsys)

    assert code == 3, out
    assert "guard-mutation: cannot mutate src/" in out and named in out and "PASS" not in out, out


def test_an_unreadable_source_file_is_named_next_to_the_checked_ones(repo, capsys, monkeypatch):
    commit(repo, {**UNTESTED, "src/locked.py": "def f(x):\n    raise ValueError\n"})
    locked = repo / "src" / "locked.py"

    def refusing(read):  # a chmod would not stop root, and CI has a job that runs as root
        def wrapper(path, *args, **kwargs):
            if Path(path) == locked:
                raise PermissionError(13, "Permission denied")
            return read(path, *args, **kwargs)
        return wrapper

    monkeypatch.setattr(Path, "read_bytes", refusing(Path.read_bytes))  # the tool's own read
    monkeypatch.setattr(shutil, "copy2", refusing(shutil.copy2))  # and the read that fills the scratch copy

    code, out = check(repo, capsys)

    assert code == 1, out
    assert "cannot mutate src/locked.py: cannot be read" in out and "SURVIVED src/calc.py:8 " in out, out


# Under C.UTF-8 (CI) a child Python writes such a name as its raw bytes; under other locales it cannot print it.
@pytest.mark.parametrize("locale", ["C.UTF-8", "C", "en_US.UTF-8"])
def test_a_source_name_that_is_not_utf8_is_checked_the_same_in_every_locale(repo, capsys, monkeypatch, locale):
    monkeypatch.setenv("LC_ALL", locale)
    _odd_name(repo)

    code, out = check(repo, capsys)

    assert code == 1 and "NO TEST src/bad?.py:2 " in out, out


def test_a_pull_request_body_that_is_not_utf8_still_gives_its_exemptions(repo, tmp_path, capsys, monkeypatch):
    line = "guard-mutation exempt: src/calc.py: assert a >= 0, \\042negative\\042: checked"
    fake_gh(tmp_path, monkeypatch, f"printf '\\377\\n{line}\\n'")
    commit(repo, UNTESTED)

    code, out = check(repo, capsys, "--pr", "7")

    assert code == 0 and "exempt src/calc.py:8 " in out, out


@pytest.mark.parametrize("name", ["PREPUSH_MUTANT_MAX", "PREPUSH_MUTANT_SECONDS"])
def test_a_cap_that_is_not_a_number_is_an_error(repo, capsys, monkeypatch, name):
    monkeypatch.setenv(name, "many")

    code = guard_mutation.main(["--repo", str(repo), "--base", "main"])

    assert code == 2 and f"{name} must be a whole number" in capsys.readouterr().err


def fake_gh(tmp_path, monkeypatch, script):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f"#!/bin/sh\n{script}\n")
    (bin_dir / "gh").chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_exemptions_are_read_from_the_pull_request(repo, tmp_path, capsys, monkeypatch):
    fake_gh(tmp_path, monkeypatch, "echo 'guard-mutation exempt: src/calc.py: assert a >= 0, \"negative\": checked'")
    commit(repo, UNTESTED)

    code, out = check(repo, capsys, "--pr", "7")

    assert code == 0 and "exempt src/calc.py:8 " in out, out


def test_a_pull_request_that_cannot_be_read_is_an_error(repo, tmp_path, capsys, monkeypatch):
    fake_gh(tmp_path, monkeypatch, "exit 1")
    commit(repo, UNTESTED)

    code = guard_mutation.main(["--repo", str(repo), "--base", "main", "--pr", "7"])

    assert code == 2 and "gh pr view failed" in capsys.readouterr().err


# removing the guard of count_down(-1) makes it loop for ever
COUNT_DOWN = "def count_down(n):\n    if n < 0:\n        raise ValueError\n    while n != 0:\n        n -= 1\n"
TEST_COUNT_DOWN = (
    "import os\nfrom pathlib import Path\n\nimport pytest\nfrom loop import count_down\n\n\n"
    "def test_negative():\n    Path({pid!r}).write_text(str(os.getpid()))\n"
    "    with pytest.raises(ValueError):\n        count_down(-1)\n"
)
# never returns, with or without the guard
TEST_HANGS = (
    "import os\nimport threading\nfrom pathlib import Path\n\nfrom loop import count_down\n\n\n"
    "def test_hangs():\n    Path({pid!r}).write_text(str(os.getpid()))\n    threading.Event().wait()\n"
)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_mutant_that_runs_past_the_cap_is_not_caught_and_leaves_no_process(repo, tmp_path, capsys):
    pid = tmp_path / "pid"
    commit(repo, {"src/loop.py": COUNT_DOWN, "tests/test_loop.py": TEST_COUNT_DOWN.format(pid=str(pid))})

    # A clock that stands still: every run gets 20 s, which the mutant, looping for ever, uses up.
    code = guard_mutation.check(repo, "main", "", 10, 20, now=lambda: 0.0)
    out = capsys.readouterr().out

    assert code == 3, out
    assert "not checked (time cap) src/loop.py:2 " in out and "the test run was cut off" in out, out
    assert not lines_of(out, "caught")
    until(lambda: not alive(int(pid.read_text())), "the cut-off test run is gone")


def test_a_mutant_that_hangs_a_test_is_not_checked_and_not_caught(repo, tmp_path, capsys):
    tests = TEST_COUNT_DOWN.format(pid=str(tmp_path / "pid")).replace(
        "def test_negative", "@pytest.mark.timeout(3)\ndef test_negative")
    commit(repo, {"src/loop.py": COUNT_DOWN, "tests/test_loop.py": tests})

    code, out = check(repo, capsys)

    assert code == 3, out
    assert "guard-mutation: not checked (hang) src/loop.py:2 " in out, out
    assert not lines_of(out, "caught") and "PASS" not in out


# --- which tests run first ----------------------------------------------------------------------------------------

def logging_test(log, label, body):
    return (f"def test_{label}():\n    with open({str(log)!r}, 'a') as f:\n        f.write('{label}\\n')\n"
            f"    {body}\n")


CATCHES = "with pytest.raises(ValueError):\n        div(1, 0)"
MISSES = "assert div(4, 2) == 2"


def ordered_repo(repo, tmp_path, changed, module, rest):
    """One added guard and three tests that can see it: one the branch adds, one in test_calc.py, one elsewhere."""
    log = tmp_path / "order.log"
    head = "import pytest\nfrom calc import div\n\n\n"
    run_git(repo, "checkout", "-q", "main")
    commit(repo, {"tests/test_calc.py": head + (logging_test(log, "module", module) if module else ""),
                  "tests/test_a_rest.py": head + logging_test(log, "rest", rest)})
    run_git(repo, "checkout", "-q", "-B", "pr")
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_z_new.py": head + logging_test(log, "changed", changed)})
    return log


@pytest.mark.parametrize(("changed", "module", "rest", "ran", "code"), [
    # the last run of a caught guard is the failed test again, on the unchanged copy; the last stage holds every other
    # related file, the changed test's own among them
    pytest.param(CATCHES, CATCHES, CATCHES, ["changed", "changed"], 0, id="a changed test catches it: nothing else runs"),
    pytest.param(MISSES, CATCHES, CATCHES, ["changed", "module", "module"], 0, id="then the module's own tests"),
    pytest.param(MISSES, MISSES, CATCHES, ["changed", "module", "rest", "rest"], 0, id="then the rest"),
    pytest.param(MISSES, MISSES, MISSES, ["changed", "module", "rest", "changed"], 1, id="every related test before it survives"),
    pytest.param(MISSES, None, CATCHES, ["changed", "rest", "rest"], 0, id="a module file without a test ends nothing"),
])
def test_the_tests_run_nearest_first_and_stop_at_the_first_failure(repo, tmp_path, capsys, changed, module, rest, ran, code):
    log = ordered_repo(repo, tmp_path, changed, module, rest)

    got, out = check(repo, capsys)

    assert got == code, out
    assert log.read_text().split() == ran, out


# --- a failure the mutation did not cause, and changed tests that say nothing about the guard ----------------------

ONLY_THE_GUARD = {"src/calc.py": ONE_GUARD}
LEAKS = {"tests/test_aa.py": "import os\n\n\ndef test_sets():\n    os.environ['ZZ_LEAK'] = '1'\n",
         "tests/test_mm.py": "import os\n\n\ndef test_pops():\n    os.environ.pop('ZZ_LEAK', None)\n",
         "tests/test_zz.py": "import os\n\n\ndef test_absent():\n    assert 'ZZ_LEAK' not in os.environ\n"}


def test_state_left_by_a_changed_test_does_not_count_as_catching(repo, capsys):
    run_git(repo, "checkout", "-q", "main")
    commit(repo, LEAKS)
    run_git(repo, "checkout", "-q", "-B", "pr")
    touched = {name: LEAKS[name].replace("():\n", "():\n    pass\n") for name in ("tests/test_aa.py", "tests/test_zz.py")}
    commit(repo, {**ONLY_THE_GUARD, **touched})

    code, out = check(repo, capsys)

    assert code == 1 and "SURVIVED src/calc.py:2 " in out and not lines_of(out, "caught"), out


HEAD_OF_DIV = "import pytest\nfrom calc import div\n\nSEEN = []\n\n\n"
# with the guard removed something fails, but not because the guard is gone, or nothing shows that it is
NOT_A_CATCH = {
    "state left by an earlier test": "def test_one():\n    SEEN.append(div(4, 2))\n\n\ndef test_two():\n    assert not SEEN\n",
    "another parameter fails anyway": "@pytest.mark.parametrize('n', [0, 1])\ndef test_n(n):\n    assert n == 0\n",
    "a teardown fails anyway": ("@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError\n\n\n"
                                "def test_down(broken):\n    pass\n"),
    "skipped on the unchanged copy": ("def test_zero():\n    try:\n        div(1, 0)\n    except ValueError:\n"
                                      "        pytest.skip('x')\n"),
}


@pytest.mark.parametrize("body", NOT_A_CATCH.values(), ids=NOT_A_CATCH)
def test_a_failure_the_guard_does_not_explain_is_not_a_catch(repo, capsys, body):
    commit(repo, {**ONLY_THE_GUARD, "tests/test_calc.py": HEAD_OF_DIV + body})

    code, out = check(repo, capsys)

    assert code == 3 and "tests fail in the copy before any change" in out and not lines_of(out, "caught"), out


def test_a_skipped_parameter_does_not_hide_a_catch_by_another_one(repo, capsys):
    catches = ("@pytest.mark.parametrize('b', [pytest.param(1, marks=pytest.mark.skip), 0])\ndef test_b(b):\n"
               "    with pytest.raises(ValueError):\n        div(1, b)\n")
    commit(repo, {**ONLY_THE_GUARD, "tests/test_calc.py": HEAD_OF_DIV + catches})

    code, out = check(repo, capsys)

    assert code == 0 and "caught src/calc.py:2 " in out, out


def test_changed_tests_cut_off_by_the_time_cap_are_not_read_as_a_survivor(repo, capsys):
    # the only test that reaches the guard is a changed one, which never returns without it
    reaches = ("import importlib\nimport threading\n\n\ndef test_reaches():\n    try:\n"
               "        importlib.import_module('o' + 'ther').f(None)\n    except ValueError:\n        return\n"
               "    threading.Event().wait()\n")
    commit(repo, {"src/other.py": "def f(x):\n    if x is None:\n        raise ValueError('x')\n    return x\n",
                  "tests/test_reach.py": reaches})

    code = guard_mutation.check(repo, "main", "", 10, 20, now=lambda: 0.0)
    out = capsys.readouterr().out

    assert code == 3 and "not checked (time cap) src/other.py:2 " in out and "SURVIVED" not in out, out


@pytest.mark.parametrize("unrelated", [
    "from pathlib import Path\n\n\ndef test_git():\n    assert (Path(__file__).parent.parent / '.git').exists()\n",
    "import pytest\n\n\n@pytest.fixture\ndef test_data():\n    return 1\n\n\ndef test_uses(test_data):\n    pass\n",
    "import threading\nimport pytest\n\n\n@pytest.mark.timeout(3)\ndef test_slow():\n    threading.Event().wait()\n",
], ids=["fails in the copy anyway", "an id pytest does not collect", "runs into its time limit"])
def test_a_changed_test_that_says_nothing_about_the_guard_leaves_the_verdict_to_the_rest(repo, capsys, unrelated):
    commit(repo, {**ONLY_THE_GUARD, "tests/test_other.py": unrelated})

    code, out = check(repo, capsys)

    assert code == 1 and "SURVIVED src/calc.py:2 " in out, out


def test_a_report_of_an_earlier_run_is_not_read_as_this_ones(repo, tmp_path):
    (tmp_path / "copy").mkdir()
    scratch = guard_mutation.Scratch(repo, tmp_path / "copy")
    (scratch.root / "scripts" / "test.sh").write_text("#!/bin/sh\nexit 1\n")
    (scratch.root / "result.xml").write_text(
        '<testsuite><testcase classname="tests.test_calc" name="test_old"><failure message="x"/></testcase></testsuite>')

    assert scratch.tests(["tests/test_calc.py"], 20) == (1, "", "")


def test_the_tests_in_the_copy_do_not_get_the_night_runs_switch(repo, tmp_path, monkeypatch):
    # the repo's own tests of this tool run in the copy, and expect the cap
    monkeypatch.setenv("GUARD_MUTATION_ALL_FILES", "1")
    (tmp_path / "copy").mkdir()

    assert "GUARD_MUTATION_ALL_FILES" not in guard_mutation.Scratch(repo, tmp_path / "copy").env


@pytest.mark.parametrize(("path", "text", "expected", "code"), [
    ("src/calc.py", 'assert a >= 0, "negative"', ['SURVIVED src/calc.py:8 `assert a >= 0, "negative"`'], 1),
    ("src/calc.py", 'if b == 0: raise ValueError("b is zero")', ["caught src/calc.py:2 "], 0),
    ("src/calc.py", "assert a > 100", ["gone src/calc.py `assert a > 100`"], 0),
    ("src/nothing.py", "assert a", ["gone src/nothing.py `assert a`"], 0),
    ("src/calc.py", "", ["caught src/calc.py:2 ", "SURVIVED src/calc.py:8 "], 1),
], ids=["a survivor", "a caught one", "no such guard", "no such file", "every guard of the file"])
def test_one_named_guard_is_checked_whatever_the_branch_added(repo, capsys, path, text, expected, code):
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": TEST_DIV})
    run_git(repo, "branch", "-f", "main", "HEAD")  # nothing is new against the base

    got, out = check(repo, capsys, "--guard-path", path, "--guard-text", text)

    verdicts = [ln.removeprefix("guard-mutation: ") for ln in out.splitlines()
                if ln.startswith(("guard-mutation: caught ", "guard-mutation: SURVIVED ", "guard-mutation: gone "))]
    assert got == code and len(verdicts) == len(expected), out
    assert all(v.startswith(e) for v, e in zip(verdicts, expected, strict=True)), out


def test_a_named_guard_in_a_file_that_does_not_parse_is_not_called_gone(repo, capsys):
    commit(repo, {"src/broken.py": "def f(:\n"})

    code, out = check(repo, capsys, "--guard-path", "src/broken.py", "--guard-text", "assert a")

    assert code == 3 and "cannot mutate src/broken.py: does not parse" in out and " gone " not in out, out


def test_a_named_guard_runs_the_tests_of_its_own_commit_first(repo, capsys):
    # it names the module in two pieces, so no rule relates this file to the guard: only its commit does
    hidden = ('import importlib\n\nimport pytest\n\n\ndef test_zero():\n'
              '    with pytest.raises(ValueError):\n        importlib.import_module("ca" + "lc").div(1, 0)\n')
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_hidden.py": hidden})
    added = run_git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/a.md": "later\n"})
    run_git(repo, "branch", "-f", "main", "HEAD")  # nothing is changed against the base any more
    named = ("--guard-path", "src/calc.py", "--guard-text", 'if b == 0: raise ValueError("b is zero")')

    assert check(repo, capsys, *named)[0] == 1
    code, out = check(repo, capsys, *named, "--tests-of", added)

    assert code == 0 and "guard-mutation: caught src/calc.py:2 " in out, out


def test_an_edited_test_and_a_second_file_of_the_module_run_before_the_rest(repo, tmp_path, capsys):
    log = tmp_path / "order.log"
    head = "import pytest\nfrom calc import div\n\n\n"
    run_git(repo, "checkout", "-q", "main")
    commit(repo, {"tests/test_calc_more.py": head + logging_test(log, "more", CATCHES),
                  "tests/test_a_rest.py": head + logging_test(log, "rest", CATCHES),
                  "tests/test_z_edited.py": head + logging_test(log, "edited", "assert True")})
    run_git(repo, "checkout", "-q", "-B", "pr")
    commit(repo, {**ONLY_THE_GUARD, "tests/test_z_edited.py": head + logging_test(log, "edited", MISSES)})

    code, out = check(repo, capsys)

    assert code == 0, out
    assert log.read_text().split() == ["edited", "more", "more"], out


def test_a_changed_test_counts_for_a_guard_in_a_file_it_does_not_name(repo, capsys):
    reaches = ("import importlib\nimport pytest\n\n\ndef test_reaches():\n"
               "    with pytest.raises(ValueError):\n        importlib.import_module('o' + 'ther').f(None)\n")
    commit(repo, {"src/other.py": "def f(x):\n    if x is None:\n        raise ValueError('x')\n    return x\n",
                  "tests/test_reach.py": reaches})

    code, out = check(repo, capsys)

    assert code == 0 and "caught src/other.py:2 " in out, out


@pytest.mark.parametrize("files", [
    {"src/loop.py": COUNT_DOWN, "tests/test_loop.py": TEST_HANGS},
    {"src/loop.py": "import threading\n\nthreading.Event().wait()\n\n\n" + COUNT_DOWN,
     "tests/test_loop.py": "import loop\n"},
], ids=["the tests before any change", "the import check"])
def test_running_out_of_time_before_the_first_mutant_is_reported_as_the_time_cap(repo, tmp_path, capsys, files):
    commit(repo, {name: text.replace("{pid!r}", repr(str(tmp_path / "pid"))) for name, text in files.items()})

    code, out = check(repo, capsys, "--max-seconds", "5")

    assert code == 3, out
    assert "not checked (time cap) src/loop.py:" in out, out
    assert "tests fail" not in out and "environment" not in out, out


@pytest.mark.parametrize("returncode", [2, 1], ids=["interrupted", "1 with no failed test to name"])
def test_a_test_run_that_ends_without_a_failed_test_has_not_caught_the_guard(repo, capsys, returncode):
    tests = (
        "import pytest\nfrom calc import div\n\n\ndef test_zero():\n    try:\n        div(1, 0)\n"
        f"    except ValueError:\n        return\n    except ZeroDivisionError:\n        pytest.exit('x', returncode={returncode})\n"
    )
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_calc.py": tests})

    code, out = check(repo, capsys)

    assert code == 3, out
    assert "cannot mutate src/calc.py:2 " in out and f"exit code {returncode}" in out and not lines_of(out, "caught"), out


def test_a_failed_test_that_does_not_finish_on_the_unchanged_copy_has_not_caught_the_guard(repo, capsys):
    # fails at once with the guard removed, and never returns with it
    tests = (
        "import threading\nfrom calc import div\n\n\ndef test_zero():\n    try:\n        div(1, 0)\n"
        "    except ValueError:\n        threading.Event().wait()\n"
    )
    commit(repo, {"src/calc.py": ONE_GUARD, "tests/test_calc.py": tests})

    # A clock that stands still: every run gets 20 s, which the run on the unchanged copy uses up.
    code = guard_mutation.check(repo, "main", "", 10, 20, now=lambda: 0.0)
    out = capsys.readouterr().out

    assert code == 3, out
    assert "not checked (time cap) src/calc.py:2 " in out and "did not finish on the unchanged copy" in out, out
    assert not lines_of(out, "caught")


# --- the scratch copy holds what the tests read -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["docs/a.md", "ui/src/screens/A.tsx", ".github/workflows/t.yml", "notes.txt"])
def test_a_test_may_read_any_file_of_the_repo(repo, capsys, name):
    reads = TEST_DIV + f"\n\ndef test_reads():\n    assert (Path(__file__).parent.parent / {name!r}).read_text()\n"
    commit(repo, {"src/calc.py": TWO_GUARDS, "tests/test_calc.py": "from pathlib import Path\n" + reads})
    write(repo, {name: "text\n"})  # notes.txt and the rest: tracked or not, as long as git does not ignore it

    code, out = check(repo, capsys)

    assert code == 1 and "caught src/calc.py:2 " in out, out


def test_an_ignored_file_is_not_copied(repo, capsys):
    reads = TEST_DIV + "\n\ndef test_no_env():\n    assert not (Path(__file__).parent.parent / 'local.env').exists()\n"
    commit(repo, {".gitignore": "local.env\n", "src/calc.py": TWO_GUARDS,
                  "tests/test_calc.py": "from pathlib import Path\n" + reads})
    write(repo, {"local.env": "FAKE=1\n"})

    code, out = check(repo, capsys)

    assert code == 1 and "caught src/calc.py:2 " in out, out


# --- stopping the tool cleans up --------------------------------------------------------------------------------

@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=["term", "int", "hup"])
def test_a_stopped_run_leaves_no_copy_and_no_test_process(repo, tmp_path, signum):
    pid = tmp_path / "pid"
    commit(repo, {"src/loop.py": COUNT_DOWN, "tests/test_loop.py": TEST_HANGS.format(pid=str(pid))})
    tool = subprocess.Popen(
        [sys.executable, "-m", "tools.guard_mutation", "--repo", str(repo), "--base", "main"],
        cwd=REAL_TEST_SH.parent.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        until(lambda: pid.exists() and pid.read_text(), "the test run in the copy has started")
        assert list(tmp_path.glob("mpt-*"))

        tool.send_signal(signum)

        assert tool.wait(timeout=30) == 128 + signum
        assert not list(tmp_path.glob("mpt-*"))
        until(lambda: not alive(int(pid.read_text())), "the test run is gone")
    finally:
        if tool.poll() is None:
            tool.kill()
        if pid.exists() and pid.read_text() and alive(int(pid.read_text())):
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "only on disk"])
def test_a_deleted_source_file_is_not_a_guard_problem(tmp_path, capsys, committed):
    r = _guarded_base(tmp_path)
    (r / "src" / "calc.py").unlink()
    if committed:
        run_git(r, "commit", "-q", "-a", "-m", "delete")

    code, out = check(r, capsys)

    assert code == 0 and "no guard added" in out, out


def test_a_symlink_the_branch_did_not_change_is_not_reported(tmp_path, capsys):
    r = make_repo(tmp_path)
    (r / "src" / "link.py").symlink_to("calc.py")
    run_git(r, "add", ".")
    run_git(r, "commit", "-q", "-m", "link")
    run_git(r, "branch", "-f", "main")

    code, out = check(r, capsys)

    assert code == 0 and "no guard added" in out, out


def test_the_copy_writes_nothing_through_a_folder_that_became_a_symlink(repo, tmp_path, capsys, monkeypatch):
    base = tmp_path / "a" / "b"
    base.mkdir(parents=True)
    monkeypatch.setenv("PREPUSH_TMP_BASE", str(base))
    commit(repo, {"data/pkg/sub/mod.txt": "x\n", **UNTESTED})
    shutil.rmtree(repo / "data" / "pkg")
    (repo / "data" / "pkg").symlink_to("../../../outside")  # from the repo: tmp_path's parent; from the copy: elsewhere
    (tmp_path.parent / "outside" / "sub").mkdir(parents=True, exist_ok=True)
    (tmp_path.parent / "outside" / "sub" / "mod.txt").write_text("y\n")
    (tmp_path / "a" / "outside").mkdir()

    check(repo, capsys)

    assert list((tmp_path / "a" / "outside").iterdir()) == []


def test_a_second_signal_is_ignored_while_the_first_one_cleans_up():
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    with guard_mutation.stoppable():
        with pytest.raises(SystemExit):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

        assert [signal.getsignal(s) for s in signals] == [signal.SIG_IGN] * 3


def test_the_signal_handlers_of_the_caller_are_put_back(repo, capsys):
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)]

    check(repo, capsys)

    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)] == before


# --- which new file counts as moved from which deleted one ------------------------------------------------------

def test_a_new_file_that_is_mostly_different_is_not_a_moved_one(tmp_path, capsys):
    r = _guarded_base(tmp_path)
    (r / "src" / "calc.py").unlink()
    filler = "".join(f"X{n} = {n}\n" for n in range(20))
    write(r, {"src/other.py": filler + ONE_GUARD})

    code, out = check(r, capsys)

    assert code == 1 and "NO TEST src/other.py:" in out, out


def test_one_deleted_file_explains_only_one_new_file(tmp_path, capsys):
    r = _guarded_base(tmp_path)
    (r / "src" / "calc.py").unlink()
    write(r, {"src/first.py": ONE_GUARD, "src/second.py": ONE_GUARD})

    code, out = check(r, capsys)

    assert code == 1 and "NO TEST src/second.py:2 " in out and "src/first.py" not in out, out


def test_a_symlink_does_not_take_the_place_of_the_moved_file(tmp_path, capsys):
    r = _guarded_base(tmp_path)
    write(r, {"same.py": ONE_GUARD})
    _move(r, "not staged")
    (r / "src" / "a_link.py").symlink_to("../same.py")

    code, out = check(r, capsys)

    assert code == 3, out
    assert "cannot mutate src/a_link.py: not a regular file" in out and "src/sums.py" not in out, out


def test_an_unreadable_new_file_next_to_a_deleted_one_is_named(tmp_path, capsys, monkeypatch):
    r = _guarded_base(tmp_path)
    _move(r, "not staged")
    moved, read = r / "src" / "sums.py", Path.read_bytes

    def refuse(path):
        if path == moved:
            raise PermissionError(13, "Permission denied")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)

    code, out = check(r, capsys)

    assert code == 3 and "cannot mutate src/sums.py: cannot be read" in out, out


# the lines of ONE_GUARD and more, in another order: alike enough for a count of lines, not for a move
LINES_IN_ANOTHER_ORDER = 'def g(a):\n    return a / b\n    for x in a:\n        raise ValueError("b is zero")\n    pass\nx = 1\n'


def test_shared_lines_in_another_order_are_not_a_move(tmp_path, capsys):
    r = _guarded_base(tmp_path)
    (r / "src" / "calc.py").unlink()
    write(r, {"src/other.py": LINES_IN_ANOTHER_ORDER})

    code, out = check(r, capsys)

    assert code == 1 and "NO TEST src/other.py:4 " in out, out


def test_a_symlink_that_points_at_itself_is_refused_like_any_symlink(repo, capsys):
    (repo / "src" / "loop.py").symlink_to("loop.py")

    code, out = check(repo, capsys)

    assert code == 3 and "cannot mutate src/loop.py: not a regular file" in out, out


def test_a_folder_that_became_a_symlink_loop_does_not_stop_the_copy(repo, capsys):
    commit(repo, {"data/pkg/mod.txt": "x\n", **UNTESTED})
    shutil.rmtree(repo / "data" / "pkg")
    (repo / "data" / "pkg").symlink_to("pkg")

    code, out = check(repo, capsys)

    assert code == 1 and "caught src/calc.py:2 " in out, out
