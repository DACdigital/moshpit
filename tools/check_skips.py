"""The CI skip gate: every skipped test must be in the allow list, matched by node id and reason.

Run: uv run python tools/check_skips.py --junit PATH --allowed PATH

The git matrix job runs the suite with --junitxml and checks it against ALLOWED_SKIPS, written as one
"node id: reason" entry per line: path::test_name, plus the parameter id of a parametrized test
(tests/x.py::test_y[default]: reason). The entries live in .github/workflows/tests.yml; this tool is
the "No skipped test outside the allow list" step.

The junit file is the only data source: a testcase's classname and name give the node id (tests.test_x
becomes tests/test_x.py), and its <skipped> message gives the reason. A <skipped> entry typed
pytest.xfail is an expected failure, not a skip, and does not count; every other <skipped> does,
whatever its type. Line numbers play no part, so an edit above a skip moves the line without breaking
the job. A skip is allowed only when its node id and its reason both match an entry; a skip that is not
listed, or listed with a different reason, is a violation. Allow-list entries that no skip matches are stale, not fatal: the old line-based gate never
failed on them either.

Fails closed: a junit file that is missing, unreadable, does not parse, or holds no test cases at all,
and an allow-list line without a ": reason", exit 2 (the check could not run). Violations exit 1. Exit
0 when every skip is allowed, including the healthy case of a suite that skipped nothing.
"""

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


class SkipCheckError(Exception):
    """The check could not run: unreadable junit data or a malformed allow list."""


def node_id(classname: str, name: str) -> str:
    """The pytest node id of a junit testcase: tests.test_x and test_y give tests/test_x.py::test_y."""
    if not classname:
        raise SkipCheckError(f"testcase {name!r} has no classname")
    return f"{classname.replace('.', '/')}.py::{name}"


def parse_junit(path: Path) -> list[tuple[str, str]]:
    """Every skipped testcase in a junit xml file as (node id, reason), in file order.

    A <skipped> typed pytest.xfail is an expected failure junit also records as skipped; it is not a
    skip and is not counted. Raises SkipCheckError when the file cannot be read, does not parse, or
    holds no test cases: with no suite results there is no skip data to check, and the job must fail
    rather than pass.
    """
    try:
        tree = ET.parse(path)
    except OSError as e:
        raise SkipCheckError(f"cannot read {path}: {e}") from e
    except ET.ParseError as e:
        raise SkipCheckError(f"{path} does not parse as junit xml: {e}") from e
    cases = list(tree.iter("testcase"))
    if not cases:
        raise SkipCheckError(f"{path} holds no test cases: the suite did not run")
    skips = []
    for case in cases:
        skipped = case.find("skipped")
        if skipped is None or skipped.get("type") == "pytest.xfail":
            continue
        skips.append((node_id(case.get("classname", ""), case.get("name", "")), skipped.get("message") or ""))
    return skips


def parse_allowed(path: Path) -> dict[str, str]:
    """The allow list as {node id: reason}. Blank lines are skipped; every other line is "node id: reason"."""
    try:
        text = path.read_text()
    except OSError as e:
        raise SkipCheckError(f"cannot read {path}: {e}") from e
    allowed: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        node, sep, reason = line.partition(": ")
        if not sep:
            raise SkipCheckError(f'{path}:{n}: not a "node id: reason" entry: {line}')
        allowed[node] = reason
    return allowed


def check(skips: list[tuple[str, str]], allowed: dict[str, str]) -> list[str]:
    """One line per skip that is not in the allow list, or is allowed with a different reason."""
    bad = []
    for node, reason in skips:
        if node not in allowed:
            bad.append(f"{node}: not in the allow list (skipped: {reason})")
        elif allowed[node] != reason:
            bad.append(f"{node}: allowed reason {allowed[node]!r}, skipped with {reason!r}")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--junit", required=True, help="the pytest --junitxml file of the suite run")
    ap.add_argument("--allowed", required=True, help="the allow list, one 'node id: reason' per line")
    a = ap.parse_args(argv)
    try:
        skips = parse_junit(Path(a.junit))
        allowed = parse_allowed(Path(a.allowed))
    except SkipCheckError as e:
        print(f"check_skips: {e}", file=sys.stderr)
        return 2
    bad = check(skips, allowed)
    if bad:
        print("Skipped tests outside the allow list:")
        for line in bad:
            print(f"- {line}")
        return 1
    print(f"check_skips: {len(skips)} skipped test(s), all in the allow list.")
    return 0


if __name__ == "__main__":
    sys.exit(main())