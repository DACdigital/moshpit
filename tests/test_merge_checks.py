"""Go, wait or stop for the checks of the commit that would be merged."""

import pytest

from moshpit.flow import merge_checks
from moshpit.integrations.forge_merge import Checks

LONG = 3600
QUIET = merge_checks.QUIET_SECONDS


def checks(*outcomes, suites=False):
    return Checks([(f"c{i}-{o}", o) for i, o in enumerate(outcomes)], suites)


# name: (checks, no_checks, unchanged for, verdict, why, the check names it gives)
TABLE = {
    "cannot read": (None, False, LONG, "wait", "unreadable", ()),
    "cannot read, no checks set": (None, True, LONG, "wait", "unreadable", ()),
    "all green": (checks("ok", "ok"), False, QUIET, "go", "green", ()),
    "green, not long enough": (checks("ok"), False, QUIET - 1, "wait", "settling", ()),
    "green, suites not readable": (checks("ok", suites=None), False, QUIET, "go", "green", ()),
    "green, a suite still runs": (checks("ok", suites=True), False, LONG, "wait", "running", ()),
    "one runs": (checks("ok", "running"), False, LONG, "wait", "running", ("c1-running",)),
    "one failed": (checks("ok", "failed"), False, LONG, "stop", "failed", ("c1-failed",)),
    "failed while others run": (checks("running", "failed", "unknown", suites=True), False, 0, "stop", "failed",
                                ("c1-failed",)),
    "one not understood": (checks("ok", "unknown"), False, LONG, "wait", "unreadable", ("c1-unknown",)),
    "not understood, one runs": (checks("running", "unknown"), False, LONG, "wait", "unreadable", ("c1-unknown",)),
    "an outcome nobody named": (checks("ok", "odd"), False, LONG, "wait", "unreadable", ("c1-odd",)),
    "no check": (checks(), False, LONG, "wait", "empty", ()),
    "no check, set so": (checks(), True, QUIET, "go", "no_checks", ()),
    "no check, set so, suites not readable": (checks(suites=None), True, QUIET, "go", "no_checks", ()),
    "no check, set so, not long enough": (checks(), True, QUIET - 1, "wait", "settling", ()),
    "no check, set so, a suite still runs": (checks(suites=True), True, LONG, "wait", "running", ()),
    "set so, a check failed": (checks("failed"), True, LONG, "stop", "failed", ("c0-failed",)),
    "set so, a check runs": (checks("running"), True, LONG, "wait", "running", ("c0-running",)),
}


@pytest.mark.parametrize(("got", "no_checks", "unchanged", "verdict", "why", "names"), TABLE.values(), ids=TABLE)
def test_decision(got, no_checks, unchanged, verdict, why, names):
    assert merge_checks.decide(got, no_checks=no_checks, unchanged_for=unchanged) == merge_checks.Decision(
        verdict, why, names)


def test_green_has_to_last_two_minutes():
    assert QUIET == 120


def test_what_counts_as_unchanged():
    def seen(*entries, suites=False):
        return merge_checks.snapshot("a" * 40, Checks(list(entries), suites))

    a, b = ("lint", "ok"), ("test", "ok")
    assert seen(a, b) == seen(b, a)  # GitHub may give another order
    for other in (seen(a), seen(a, b, b), seen(a, ("test", "running")), seen(a, b, suites=True),
                  seen(a, b, suites=None)):
        assert other != seen(a, b)
    new_commit = merge_checks.snapshot("b" * 40, Checks([a, b], False))
    assert new_commit != seen(a, b)  # a new commit starts its own quiet time
