"""Which tests the `pytest` job of a pull request whose base is not main runs.

Run in CI: python3 -m tools.ci_select --base origin/BASE [--repo DIR]

Writes to $GITHUB_OUTPUT `files=` (the test files, space separated; empty means every test) and `picked=` (one line
saying which it is), and that line to $GITHUB_STEP_SUMMARY. The files are those tools/select_tests.py maps the diff
to, always the guard tests (the list in scripts/prepush.sh, and EXTRA_GUARDS), and every UI test when ui/ changed.
Every test runs when a changed path is on RUNS_ALL, is a file of tests/ that is not a test, or is a file of src/ no
test is found for, when more than half of the test files would run, and whenever the choice cannot be made.
"""

import argparse
import fnmatch
import os
import re
import sys
from pathlib import Path

from tools import select_tests

RUNS_ALL = (".github/workflows/*", "pyproject.toml", "uv.lock", "*conftest.py", "scripts/test.sh", "tools/ci_select.py",
            "tools/select_tests.py")  # `*` matches across folders
EXTRA_GUARDS = ("tests/test_guard_mutation.py",)  # a guard test too slow for the local prepush list
SAFE_NAME = re.compile(r"tests/[\w./-]+")  # the job passes the names through a shell


def guards(repo: Path) -> list[str]:
    text = (repo / "scripts" / "prepush.sh").read_text(encoding="utf-8")
    block = re.search(r"^guards=\(\n(.*?)^\)$", text, re.MULTILINE | re.DOTALL)
    if block is None:
        raise ValueError("no guard list in scripts/prepush.sh")
    return [*block.group(1).split(), *EXTRA_GUARDS]


def runs_all(path: str) -> bool:
    helper = path.startswith("tests/") and not fnmatch.fnmatch(Path(path).name, "test_*.py")
    return helper or any(fnmatch.fnmatchcase(path, pattern) for pattern in RUNS_ALL)


def pick(repo: Path, changed: list[str]) -> tuple[list[str], str]:
    """(test files, why every test runs). One of the two is empty."""
    if not changed:
        return [], "no changed file was found"
    listed = sorted(path for path in changed if runs_all(path))
    if listed:
        return [], f"{listed[0]} changed"
    plan = select_tests.build(repo, changed, [])
    lost = [path for path in plan.unmapped if path.startswith("src/")]
    if lost:
        return [], f"no test is mapped to {lost[0]}"
    chosen = set(plan.selected) | set(guards(repo))
    if any(path.startswith("ui/") for path in changed):
        chosen |= {f"tests/{p.name}" for p in (repo / "tests").glob("test_ui_*.py")}
    missing = sorted(t for t in chosen if not (repo / t).is_file() or not SAFE_NAME.fullmatch(t))
    if missing:
        return [], f"a chosen test file is not there or oddly named: {missing[0]!r}"
    total = len(list((repo / "tests").rglob("test_*.py")))
    if 2 * len(chosen) > total:
        return [], f"{len(chosen)} of {total} test files are chosen, more than half"
    return sorted(chosen), ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--repo", default=".")
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()
    try:
        files, why = pick(repo, select_tests.changed_files(repo, a.base, "HEAD"))
        total = len(list((repo / "tests").rglob("test_*.py")))
    except Exception as e:  # noqa: BLE001  (whatever goes wrong, every test runs)
        files, why, total = [], f"the choice failed: {type(e).__name__}", 0
    said = f"all tests: {why}" if why else f"selected tests only: {len(files)} of {total} test files"
    said = " ".join(said.split())  # one line: a file name must not add a line to the output file
    print(said)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"files={' '.join(files)}\npicked={said}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(said + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
