"""The CI skip gate: every skipped test must be in the allow list, matched by node id and reason.

Run: uv run python tools/check_skips.py --skips PATH [PATH ...] --allowed PATH

Each part of a suite in CI runs with `-p tests.skip_report --skip-report=PATH`; that plugin
(tests/skip_report.py) records every skipped test by pytest's own node id and its reason. The gate checks
that file against ALLOWED_SKIPS, written as one "node id: reason" entry per line, for example
tests/x.py::test_y[default]: reason. The entries live in .github/workflows/tests.yml; this tool is the
"No skipped test outside the allow list" step of the pytest and git matrix jobs, which judges the reports of all parts
together: an entry is stale only when no part skipped it.

A skip is allowed only when its node id and its reason both equal an entry exactly: no prefix, no
substring, no pattern. A skip that is not listed, or listed with a different reason, is a violation.
An expected failure (xfail) is not a skip; the plugin leaves it out. Line numbers play no part, so an
edit above a skip moves nothing. A module-level skip has the module path as its node id.

An entry ends at the first ": " outside [...], so a parameter id may contain ": " and so may a reason.
Allow-list entries that no skip matched are stale: they are printed as a warning, not a failure.

Fails closed (exit 2, the check could not run): a report that is missing, unreadable, does not parse, has
no "ran" count above 0 (the plugin was not loaded, or no test ran), or is malformed; an allow-list entry
without a ": reason" or with unbalanced brackets; a node id listed twice. Violations exit 1. Exit 0 when
every skip is allowed, including the healthy case of a suite that skipped nothing.
"""

import argparse
import json
import sys
from pathlib import Path


class SkipCheckError(Exception):
    """The check could not run: unreadable report data or a malformed allow list."""


def parse_report(path: Path) -> list[tuple[str, str]]:
    """Every skip in the plugin's report as (node id, reason), in file order.

    Raises SkipCheckError when the file cannot be read, is not the plugin's format, or says no test ran:
    with no run results there is no skip data to check, and the job must fail rather than pass.
    """
    try:
        data = json.loads(path.read_text())
    except OSError as e:
        raise SkipCheckError(f"cannot read {path.name}: {e.strerror or type(e).__name__}") from e
    except ValueError as e:  # includes bad JSON and non-UTF-8 bytes
        raise SkipCheckError(f"{path.name} does not parse as a skip report: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise SkipCheckError(f"{path.name} is not a skip report")
    ran = data.get("ran")
    if not isinstance(ran, int) or isinstance(ran, bool) or ran < 1:
        raise SkipCheckError(f"{path.name} says no test ran: the suite did not run or the plugin was not loaded")
    entries = data.get("skips")
    if not isinstance(entries, list):
        raise SkipCheckError(f"{path.name} has no skips list")
    skips = []
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("nodeid"), str) or not isinstance(item.get("reason"), str):
            raise SkipCheckError(f"{path.name} has a skip without a node id and a reason")
        skips.append((item["nodeid"], item["reason"]))
    return skips


def split_entry(line: str) -> tuple[str, str]:
    """Split "node id: reason" at the first ": " outside [...]. Raises SkipCheckError when there is none."""
    depth = 0
    for i, ch in enumerate(line):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                raise SkipCheckError(f"unbalanced brackets in the node id: {line}")
        elif depth == 0 and line.startswith(": ", i):
            if i == 0:
                break
            return line[:i], line[i + 2:]
    if depth != 0:
        raise SkipCheckError(f"unbalanced brackets in the node id: {line}")
    raise SkipCheckError(f'not a "node id: reason" entry: {line}')


def parse_allowed(path: Path) -> dict[str, str]:
    """The allow list as {node id: reason}. Blank lines are skipped; every other line is "node id: reason"."""
    try:
        text = path.read_text()
    except OSError as e:
        raise SkipCheckError(f"cannot read {path.name}: {e.strerror or type(e).__name__}") from e
    except ValueError as e:
        raise SkipCheckError(f"{path.name} is not text: {type(e).__name__}") from e
    allowed: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        node, reason = split_entry(line)
        if node in allowed:
            raise SkipCheckError(f"duplicate node id in the allow list: {node}")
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


def stale(skips: list[tuple[str, str]], allowed: dict[str, str]) -> list[str]:
    """Allow-list node ids that no skip matched."""
    seen = {node for node, _ in skips}
    return [node for node in allowed if node not in seen]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--skips", required=True, nargs="+", help="the skip reports written by tests/skip_report.py")
    ap.add_argument("--allowed", required=True, help="the allow list, one 'node id: reason' per line")
    a = ap.parse_args(argv)
    try:
        # A module-level skip is in the report of every part: count it once.
        skips = list(dict.fromkeys(skip for path in a.skips for skip in parse_report(Path(path))))
        allowed = parse_allowed(Path(a.allowed))
    except SkipCheckError as e:
        print(f"check_skips: {e}", file=sys.stderr)
        return 2
    old = stale(skips, allowed)
    if old:
        print("check_skips: warning: stale allow-list entries (no skip matched; not a failure):")
        for node in old:
            print(f"- {node}")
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
