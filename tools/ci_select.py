"""Which tests the `pytest` jobs of a pull request run.

Run in CI: python3 -m tools.ci_select --base origin/BASE [--repo DIR]

Writes to $GITHUB_OUTPUT `files=` (the test files, space separated; empty means every test), `picked=` (one line saying
which it is) and `one_job=` (`true` when the job runs them unsplit: a choice of at most ONE_JOB_FILES files; `false`
splits them into the parts of the whole suite), and that line to $GITHUB_STEP_SUMMARY. The files are those
tools/select_tests.py maps the diff to, the tests that import a changed test file (at every level), always the guard
tests (the list in scripts/prepush.sh, and EXTRA_GUARDS), and every UI test when ui/ changed: test_ui_* and the tests
that import one. Every test runs when a changed path is on RUNS_ALL, is a file of tests/ that is not a test, or is a
file of src/ no test is found for, when a helper of tests/ imports a changed test, when more than half of the test
files would run, and whenever the choice cannot be made.

With --docs-only it chooses nothing and writes `docs_only=`: `true` when every change is to a text or a picture under
docs/, and then CI runs no test. The merge queue asks this too.
"""

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from pathlib import Path

from tools import select_tests

RUNS_ALL = (".github/workflows/*", ".python-version", "pyproject.toml", "uv.lock", "*conftest.py", "scripts/test.sh",
            "tools/ci_select.py", "tools/select_tests.py")  # `*` matches across folders
AGENT_NOTES = ("AGENTS.md", "CLAUDE.md", "SKILL.md")
DOC_TYPES = (".md", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
PLAIN_MODES = {"000000", "100644", "100755"}  # 000000: not there
EXTRA_GUARDS = ("tests/test_guard_mutation.py",)  # a guard test too slow for the local prepush list
# One job with this many test files has taken up to 14 minutes, about as long as one of the three parts of the whole
# suite (9 to 13 minutes); 92 files and more have taken up to 21.
ONE_JOB_FILES = 80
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


def importers(repo: Path, paths: list[str]) -> set[str]:
    """Every .py file of tests/ that imports one of these test files, directly or through another."""
    texts = {p.relative_to(repo).as_posix(): p.read_text(encoding="utf-8", errors="replace")
             for p in (repo / "tests").rglob("*.py")}
    found: set[str] = set()
    todo = list(paths)
    while todo:
        module = todo.pop().removesuffix(".py").replace("/", ".")
        new = {t for t, text in texts.items() if t not in found and select_tests.imports(text, module)}
        found |= new
        todo += new
    return found


def docs_only(changed: list[str]) -> bool:
    """True when the tests may be left out: every changed path is a text or a picture under docs/. Any other type
    there may be read by a tool (the linter reads stubs, notebooks and project files), and agent notes, skills and
    settings folders are not docs wherever they are."""
    def plain(path: str) -> bool:
        parts = path.split("/")
        return (parts[0] == "docs" and not any(part.startswith(".") for part in parts)
                and path.endswith(DOC_TYPES) and parts[-1] not in AGENT_NOTES)

    return bool(changed) and all(map(plain, changed))


def changed_plain_files(repo: Path, base: str) -> list[str]:
    """Every changed path, a rename as both of its paths. Raises when one is or was a link or a submodule."""
    done = subprocess.run(["git", "diff", "--raw", "-z", "--no-renames", "--ignore-submodules=none", f"{base}...HEAD"],
                          cwd=repo, capture_output=True, text=True, check=True)
    fields = done.stdout.split("\0")[:-1]  # `:old-mode new-mode old new status`, path, and so on
    for meta in fields[::2]:
        if not set(meta.lstrip(":").split()[:2]) <= PLAIN_MODES:
            raise ValueError("a link or a submodule changed")
    return fields[1::2]


def ask_docs_only(repo: Path, base: str) -> None:
    """Writes `docs_only=` to $GITHUB_OUTPUT: `false` whenever the changes cannot be listed as plain files."""
    try:
        said = docs_only(changed_plain_files(repo, base))
    except Exception as e:  # noqa: BLE001  (whatever goes wrong, the tests run)
        print(f"no list of plain changed files: {type(e).__name__}")
        said = False
    print(f"docs_only={str(said).lower()}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"docs_only={str(said).lower()}\n")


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
    tests = [path for path in changed if fnmatch.fnmatchcase(path, "tests/*test_*.py")]
    if any(path.startswith("ui/") for path in changed):
        ui = [f"tests/{p.name}" for p in (repo / "tests").glob("test_ui_*.py")]
        tests += ui
        plan.selected.extend(ui)
    users = importers(repo, tests)
    helpers = sorted(t for t in users if not fnmatch.fnmatchcase(Path(t).name, "test_*.py"))
    if helpers:
        return [], f"{helpers[0]} imports a changed test"
    chosen = set(plan.selected) | users | set(guards(repo))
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
    ap.add_argument("--docs-only", action="store_true", help="say only whether the diff is all under docs/")
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()
    if a.docs_only:
        ask_docs_only(repo, a.base)
        return 0
    try:
        files, why = pick(repo, select_tests.changed_files(repo, a.base, "HEAD"))
        total = len(list((repo / "tests").rglob("test_*.py")))
    except Exception as e:  # noqa: BLE001  (whatever goes wrong, every test runs)
        files, why, total = [], f"the choice failed: {type(e).__name__}", 0
    said = f"all tests: {why}" if why else f"selected tests only: {len(files)} of {total} test files"
    said = " ".join(said.split())  # one line: a file name must not add a line to the output file
    one_job = "true" if not why and len(files) <= ONE_JOB_FILES else "false"
    print(said)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"files={' '.join(files)}\npicked={said}\none_job={one_job}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(said + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
