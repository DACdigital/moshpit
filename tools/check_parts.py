"""The CI parts of one suite ran every test of it exactly once.

Run: python3 -m tools.check_parts --parts N REPORT...

Each REPORT is what one part wrote with tests/ci_part.py. Exit 0 when there is one report for each part 1..N, all
parts collected the same suite, and every collected test ran in exactly one of them. Exit 1 when not, and exit 2
when a report cannot be read.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SHOWN = 10  # node ids named per kind of problem


def read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except OSError as e:
        raise ValueError(f"cannot read {path}: {e.strerror or type(e).__name__}") from e
    except ValueError as e:
        raise ValueError(f"{path} is not a part report: {type(e).__name__}") from e
    if not (isinstance(data, dict) and isinstance(data.get("part"), int) and isinstance(data.get("of"), int)
            and all(isinstance(data.get(key), list) and all(isinstance(t, str) for t in data[key])
                    for key in ("collected", "ran"))):
        raise ValueError(f"{path} is not a part report")
    return data


def problems(reports: list[dict[str, Any]], parts: int) -> list[str]:
    numbers = sorted(r["part"] for r in reports)
    if numbers != list(range(1, parts + 1)):
        return [f"parts reported: {numbers}, expected 1 to {parts}"]
    found = [f"part {r['part']} was cut as one of {r['of']}, expected of {parts}" for r in reports if r["of"] != parts]
    suite = set(reports[0]["collected"])
    if not suite:
        found.append("the parts collected no tests")
    if any(set(r["collected"]) != suite for r in reports):
        found.append("the suites the parts collected differ")
    ran = Counter(t for r in reports for t in r["ran"])
    for label, ids in (("not run", suite - ran.keys()), ("run twice", {t for t, n in ran.items() if n > 1}),
                       ("run but not collected", ran.keys() - suite)):
        if ids:
            more = f" and {len(ids) - SHOWN} more" if len(ids) > SHOWN else ""
            found.append(f"{label}: {', '.join(sorted(ids)[:SHOWN])}{more}")
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--parts", type=int, required=True)
    ap.add_argument("reports", nargs="+")
    a = ap.parse_args(argv)
    try:
        reports = [read(Path(p)) for p in a.reports]
    except ValueError as e:
        print(f"check_parts: {e}", file=sys.stderr)
        return 2
    found = problems(reports, a.parts)
    if found:
        print("check_parts: the parts do not add up to the suite:")
        for line in found:
            print(f"- {line}")
        return 1
    counts = " + ".join(str(len(r["ran"])) for r in sorted(reports, key=lambda r: r["part"]))
    print(f"check_parts: {len(set(reports[0]['collected']))} tests, parts ran {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
