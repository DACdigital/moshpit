"""Which red tests a check may leave out: only when every red test of the run is on the accepted list and the output
shows that the run named them all. The outputs are what the four runners print."""

import pytest

from moshpit.flow.known_red import left_out

HEADER = "=========================== short test summary info ============================\n"


def pytest_out(*lines: str, summary: str, before: str = "") -> str:
    return before + HEADER + "".join(f"{line}\n" for line in lines) + f"==== {summary} in 0.12s ====\n"


def unittest_out(*heads: str, counts: str, ran: int = 3) -> str:
    return "".join(f"{h}\nTraceback...\n" for h in heads) + f"Ran {ran} tests in 0.001s\n\nFAILED ({counts})\n"


def jest_out(*names: str, failed: int, suites: str = "1 failed, 1 total", extra: str = "") -> str:
    bullets = "".join(f"  \u25cf {n}\n\n    expect(...)\n\n" for n in names)
    return f"FAIL src/a.test.js\n{bullets}{extra}Test Suites: {suites}\nTests:       {failed} failed, 1 passed, 3 total\n"


def vitest_out(*names: str, failed: int, files: str = "1 failed | 1 passed (2)", extra: str = "") -> str:
    lines = "".join(f" FAIL  {n}\nAssertionError\n" for n in names)
    return f"{lines}{extra}\n Test Files  {files}\n      Tests  {failed} failed | 1 passed (3)\n"


A, B = "t/test_a.py::test_one", "t/test_a.py::test_two"
ONE = pytest_out(f"FAILED {A} - assert 1 == 2", summary="1 failed, 2 passed")
KNOWN = {"pytest": [A, B, f"{A}[a]"], "unittest": ["m.T.test_one"], "jest": ["src/a.test.js: s \u203a one"],
         "vitest": ["src/a.test.js > s > one"]}
PY, UT = ["pytest", "-q"], ["python3", "-m", "unittest"]
JS = ["npm", "test"]
FAIL_ONE = "FAIL: test_one (m.T.test_one)"

PASSES = [
    ("pytest-one", "pytest", PY, ONE, [A]),
    ("pytest-both", "pytest", PY, pytest_out(f"FAILED {A}", f"ERROR {B} - boom", summary="1 failed, 1 error"), [A, B]),
    ("pytest-brackets-in-the-message", "pytest", PY,
     pytest_out(f"FAILED {A}[a] - assert [1] == [2]", summary="1 failed"), [f"{A}[a]"]),
    ("pytest-quiet-line", "pytest", PY, HEADER + f"FAILED {A}\n1 failed, 2 passed in 0.12s\n", [A]),
    ("unittest", "unittest", UT, unittest_out(FAIL_ONE, counts="failures=1"), ["m.T.test_one"]),
    ("jest", "jest", JS, jest_out("s \u203a one", failed=1), ["src/a.test.js: s \u203a one"]),
    ("vitest", "vitest", JS, vitest_out("src/a.test.js > s > one", failed=1), ["src/a.test.js > s > one"]),
]


@pytest.mark.parametrize("runner, cmd, output, names", [p[1:] for p in PASSES], ids=[p[0] for p in PASSES])
def test_known_red_tests_are_left_out(runner, cmd, output, names):
    assert left_out(KNOWN[runner], cmd, 1, output, "/x/scratch") == names


NEW = "t/test_a.py::test_new"
STOP = "!!!!!!!!!!!! stopping after 1 failures !!!!!!!!!!!!\n"
REFUSED = [
    ("a-new-red-test", "pytest", PY, 1, pytest_out(f"FAILED {A}", f"FAILED {NEW}", summary="2 failed")),
    ("interrupted-exit-code", "pytest", PY, 2, ONE),
    ("crashed-exit-code", "pytest", PY, -9, ONE),
    ("stopped-early", "pytest", PY, 1, pytest_out(f"FAILED {A}", summary="1 failed", before=STOP)),
    ("more-failed-than-named", "pytest", PY, 1, pytest_out(f"FAILED {A}", summary="2 failed")),
    ("two-ids-cut-to-one", "pytest", PY, 1,
     pytest_out(f"FAILED {A}[a - 1]", f"FAILED {A}[a - 2]", summary="2 failed")),
    ("a-cut-id", "pytest", PY, 1, pytest_out(f"FAILED {A}[a - 1]", summary="1 failed")),
    ("a-whole-file", "pytest", PY, 1, pytest_out("ERROR t/test_a.py - ImportError", summary="1 error")),
    ("no-count-line", "pytest", PY, 1, HEADER + f"FAILED {A}\n"),
    ("two-runs", "pytest", PY, 1, ONE + ONE),
    ("coverage", "pytest", PY, 1, ONE + "FAIL Required test coverage of 90% not reached. Total coverage: 50%\n"),
    ("no-names", "pytest", PY, 1, "boom\n"),
    ("unittest-more", "unittest", UT, 1, unittest_out(FAIL_ONE, counts="failures=2")),
    ("unittest-unexpected-success", "unittest", UT, 1,
     unittest_out(FAIL_ONE, counts="failures=1, unexpected successes=1")),
    ("unittest-module-gone", "unittest", UT, 1,
     unittest_out("ERROR: m (unittest.loader._FailedTest.m)", counts="errors=1")),
    ("unittest-class-setup", "unittest", UT, 1, unittest_out("ERROR: setUpClass (m.T)", counts="errors=1")),
    ("unittest-failfast", "unittest", [*UT, "-f"], 1, unittest_out(FAIL_ONE, counts="failures=1")),
    *[(f"unittest-flag{f}", "unittest", [*UT, f], 1, unittest_out(FAIL_ONE, counts="failures=1"))
      for f in ("-vf", "-fv", "--fail", "--failf", "--failfast")],
    ("unittest-flag-in-a-shell", "unittest", ["sh", "-c", "python3 -m unittest -vf"], 1,
     unittest_out(FAIL_ONE, counts="failures=1")),
    *[(f"jest-flag{f}", "jest", [*JS, f], 1, jest_out("s \u203a one", failed=1))
      for f in ("-b", "-ib", "--b", "--bail=1")],
    ("unittest-quoted-flag-in-a-shell", "unittest", ["sh", "-c", "python3 -m unittest '-f'"], 1,
     unittest_out(FAIL_ONE, counts="failures=1")),
    ("jest-quoted-flag-in-a-shell", "jest", ["sh", "-c", 'npx jest "--bail"'], 1, jest_out("s \u203a one", failed=1)),
    ("an-id-cut-after-a-bracket", "pytest", PY, 1,
     pytest_out(f"FAILED {A}[a] - b] - boom", summary="1 failed")),
    ("vitest-flag-bail", "vitest", [*JS, "--bail=1"], 1, vitest_out("src/a.test.js > s > one", failed=1)),
    ("an-id-cut-between-brackets", "pytest", PY, 1,
     pytest_out(f"FAILED {A}[a] - [b] - boom", summary="1 failed")),
    ("jest-suite-failed", "jest", JS, 1, jest_out("Test suite failed to run", failed=1)),
    ("jest-bail", "jest", JS, 1, jest_out("s \u203a one", failed=1, suites="1 failed, 1 of 3 total")),
    ("jest-bail-flag", "jest", [*JS, "--bail"], 1, jest_out("s \u203a one", failed=1)),
    ("jest-more", "jest", JS, 1, jest_out("s \u203a one", failed=2)),
    ("jest-threshold", "jest", JS, 1,
     jest_out("s \u203a one", failed=1, extra='Jest: "global" coverage threshold for lines (90%) not met\n')),
    ("vitest-files-not-run", "vitest", JS, 1,
     vitest_out("src/a.test.js > s > one", failed=1, files="1 failed (5)")),
    ("vitest-suite", "vitest", JS, 1, vitest_out("src/b.test.js [ src/b.test.js ]", failed=1)),
    ("vitest-unhandled", "vitest", JS, 1,
     vitest_out("src/a.test.js > s > one", failed=1, extra="     Errors  1 error\n")),
]


@pytest.mark.parametrize("runner, cmd, code, output", [p[1:] for p in REFUSED], ids=[p[0] for p in REFUSED])
def test_anything_else_is_not_left_out(runner, cmd, code, output):
    known = KNOWN[runner] + ["t/test_a.py", "t/test_a.py::test_one[a", "t/test_a.py::test_one[a]", "src/b.test.js [ src/b.test.js ]",
                             "src/a.test.js: Test suite failed to run", "setUpClass (m.T)", "m.T.setUpClass",
                             "unittest.loader._FailedTest.m"]
    assert left_out(known, cmd, code, output, "/x/scratch") is None


def test_the_checkout_folder_is_not_part_of_a_name():
    out = unittest_out("FAIL: t (/x/scratch/m.T)", counts="failures=1")
    assert left_out(["./m.T.t"], UT, 1, out, "/x/scratch") == ["./m.T.t"]
