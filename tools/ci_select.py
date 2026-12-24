"""Which tests the `pytest` job of a pull request whose base is not main runs.

Run in CI: python3 -m tools.ci_select --base origin/BASE [--repo DIR]

Writes to $GITHUB_OUTPUT `files=` (the test files, space separated; empty means every test) and `picked=` (one line
saying which it is), and that line to $GITHUB_STEP_SUMMARY. The files are those tools/select_tests.py maps the diff
to, always the guard tests (the list in scripts/prepush.sh, and EXTRA_GUARDS), and every UI test when ui/ changed.
Every test runs when a changed path is on ALWAYS_ALL, is a file of tests/ that is not a test, or is a file of src/ no
test is found for, and whenever the choice cannot be made.
"""

import argparse
import fnmatch
import os
import re
import sys
from pathlib import Path

from tools import select_tests

# always run everything. `*` matches across folders, so a new file in a listed folder is on the list too.
ALWAYS_ALL = (
    ".github/*", "pyproject.toml", "uv.lock", "*conftest.py", "scripts/test.sh", "scripts/prepush.sh",
    "tools/ci_select.py", "tools/select_tests.py", "tools/tmpfolder.py",
    "src/moshpit/sandbox*", "src/moshpit/gitsafe*", "src/moshpit/upload_pack_wrapper.py", "src/moshpit/flow/gitio.py",
    "src/moshpit/worktree.py", "src/moshpit/template.py", "src/moshpit/pathguard*", "src/moshpit/safe_*",
    "src/moshpit/privacy*", "src/moshpit/host_guard*", "src/moshpit/shellwords*", "src/moshpit/command*",
    "src/moshpit/gates/*", "src/moshpit/workers/*", "src/moshpit/integrations/*", "src/moshpit/runs/*",
    "src/moshpit/sessions/*", "src/moshpit/mirror*", "src/moshpit/push_*", "src/moshpit/stops*",
    "src/moshpit/lead.py", "src/moshpit/control_mcp.py", "src/moshpit/api.py", "src/moshpit/fs_routes.py",
    "src/moshpit/folder_dialog.py", "src/moshpit/userconfig.py", "src/moshpit/startup.py",
    "src/moshpit/prompt_edit.py", "src/moshpit/flow/acceptance.py", "src/moshpit/flow/checks.py",
    "src/moshpit/flow/deps.py", "src/moshpit/flow/dispatcher.py", "src/moshpit/flow/hygiene.py",
    "src/moshpit/flow/merge*", "src/moshpit/flow/mobilecheck.py", "src/moshpit/flow/mockup_server.py",
    "src/moshpit/flow/paths.py", "src/moshpit/flow/render*", "src/moshpit/flow/service.py",
)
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
    return helper or any(fnmatch.fnmatchcase(path, pattern) for pattern in ALWAYS_ALL)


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
