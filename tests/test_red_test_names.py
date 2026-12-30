"""The names of the red tests are read from the output of a test run, for pytest, unittest, jest and vitest. Any other
output gives no names: the run is then only red or green."""

import pytest

from moshpit.flow.first_tests import red_names

PYTEST = """\
tests/test_pay.py F.                                                     [ 66%]
tests/test_tax.py F                                                      [100%]

=================================== FAILURES ===================================
___________________________________ test_sum ___________________________________
E       assert 1 == 2
----------------------------- Captured stdout call -----------------------------
FAILED tests/test_pay.py::test_printed_by_the_test - not a result
=========================== short test summary info ============================
FAILED tests/test_pay.py::test_sum - assert 1 == 2
FAILED tests/test_tax.py::test_rate[pl-23] - AssertionError: rate
ERROR tests/test_bank.py - ModuleNotFoundError: No module named 'bank'
==================== 2 failed, 1 passed, 1 error in 0.04s =====================
"""

UNITTEST = """\
.FE
======================================================================
ERROR: test_open (test_bank.Bank.test_open)
----------------------------------------------------------------------
Traceback (most recent call last):
ValueError: closed
======================================================================
FAIL: test_sum (test_pay.Pay)
An older Python names only the class.
----------------------------------------------------------------------
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 3 tests in 0.001s

FAILED (failures=1, errors=1)
"""

JEST = """\
FAIL src/pay.test.js
  pay
    \u2713 rounds (2 ms)
    \u2715 sums (3 ms)

  \u25cf pay \u203a sums

    expect(received).toBe(expected)

FAIL src/bank.test.js (5.2 s)
  \u25cf Test suite failed to run

    Cannot find module './bank'

PASS src/tax.test.js

Summary of all failing tests
FAIL src/pay.test.js
  \u25cf pay \u203a sums

Test Suites: 2 failed, 1 passed, 3 total
Tests:       1 failed, 2 passed, 3 total
"""

VITEST = """\
 \u276f src/pay.test.ts (2 tests | 1 failed) 4ms
   \u00d7 pay > sums 3ms

\u23af\u23af\u23af\u23af\u23af\u23af\u23af Failed Tests 2 \u23af\u23af\u23af\u23af\u23af\u23af\u23af

 \x1b[31mFAIL\x1b[39m  src/pay.test.ts > pay > sums
AssertionError: expected 1 to be 2
 FAIL  src/tax.test.ts > rate
AssertionError: expected 22 to be 23

 Test Files  2 failed | 1 passed (3)
      Tests  2 failed | 4 passed (6)
"""

READ = {
    "pytest": (PYTEST, ["tests/test_bank.py", "tests/test_pay.py::test_sum", "tests/test_tax.py::test_rate[pl-23]"]),
    "unittest": (UNITTEST, ["test_bank.Bank.test_open", "test_pay.Pay.test_sum"]),
    "jest": (JEST, ["src/bank.test.js: Test suite failed to run", "src/pay.test.js: pay \u203a sums"]),
    "vitest": (VITEST, ["src/pay.test.ts > pay > sums", "src/tax.test.ts > rate"]),
}


@pytest.mark.parametrize("runner", list(READ))
def test_the_red_tests_of_a_known_runner_are_named_once_each(runner):
    output, names = READ[runner]
    assert red_names(output) == (runner, names)


NO_NAMES = {
    "another runner": "--- FAIL: TestSum (0.00s)\nFAIL\texample.com/pay\t0.002s\n",
    "no output": "",
    "two runners in one output": PYTEST + UNITTEST,
    "a summary with no red test": "=========================== short test summary info ============================\n"
                                  "==================== no tests ran in 0.01s =====================\n",
    "a name longer than a name is": UNITTEST.replace("test_pay.Pay", "p" * 600),
    "a name with a control character": UNITTEST.replace("test_pay.Pay", "test_pay.P\x07y"),
    "more names than a list holds": "".join(f"FAIL: test_{i} (m.T.test_{i})\n" for i in range(5001))
                                    + "Ran 5001 tests in 1.0s\n",
}


@pytest.mark.parametrize("case", list(NO_NAMES))
def test_output_that_cannot_be_read_gives_no_names(case):
    assert red_names(NO_NAMES[case]) is None
