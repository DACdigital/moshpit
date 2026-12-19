"""Every script under scripts/ that CI runs is a check that prepush.sh runs by glob, or a listed non-check."""

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GLOB = "scripts/check-*.sh"
# Scripts that CI runs and that are not checks, each with the reason prepush.sh does not run it by glob.
NOT_CHECKS = {
    "scripts/test.sh": "the test runner; prepush runs the related tests through it",
    "scripts/fail-to-pass.sh": "needs the PR body or an open PR; prepush runs it only when one of those exists",
}
# `scripts/name`, or a bare `name.sh` (resolved against the step's directory), not part of a longer path.
SCRIPT_TOKEN = re.compile(r"(?<![\w/.-])((?:\./)?scripts/[\w.-]+|(?:\./)?[\w.-]+\.sh)(?![\w/.-])")


def _resolve(token: str, directory: str) -> str | None:
    name = token.removeprefix("./")
    if name.startswith("scripts/"):
        return name
    if directory == "scripts" and "/" not in name and name.endswith(".sh"):
        return f"scripts/{name}"
    return None


def _walk(node, directory: str, found: set[str]) -> None:
    """Collect the scripts named in every `run` of a workflow or action, with the directory it runs in."""
    if isinstance(node, dict):
        defaults = node.get("defaults")
        if isinstance(defaults, dict) and isinstance(defaults.get("run"), dict):
            directory = defaults["run"].get("working-directory", directory)
        step_directory = node.get("working-directory", directory)
        if isinstance(node.get("run"), str):
            for token in SCRIPT_TOKEN.findall(node["run"]):
                resolved = _resolve(token, step_directory.removeprefix("./").rstrip("/"))
                if resolved:
                    found.add(resolved)
        for value in node.values():
            _walk(value, directory, found)
    elif isinstance(node, list):
        for item in node:
            _walk(item, directory, found)


def _ci_scripts(doc) -> set[str]:
    found: set[str] = set()
    _walk(doc, ".", found)
    return found


def _ci_files(root: Path) -> list[Path]:
    workflows = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    actions = sorted((root / ".github" / "actions").glob("*/action.y*ml"))
    return workflows + actions


def _all_ci_scripts(root: Path) -> set[str]:
    found: set[str] = set()
    for path in _ci_files(root):
        found |= _ci_scripts(yaml.safe_load(path.read_text(encoding="utf-8")))
    return found


def _problems(scripts: set[str]) -> list[str]:
    return [
        f"CI runs {rel}, which prepush.sh does not match with {GLOB} and which is not a listed non-check"
        for rel in sorted(scripts)
        if not fnmatch.fnmatch(rel, GLOB) and rel not in NOT_CHECKS
    ]


def _doc(*steps, **job):
    return {"jobs": {"job": {**job, "steps": list(steps)}}}


CASES = [
    ("glob match", _doc({"run": "scripts/check-new.sh"}), "allowed"),
    ("listed non-check", _doc({"run": "scripts/test.sh -rs -p no:cacheprovider"}), "allowed"),
    ("bare name in the scripts directory", _doc({"working-directory": "scripts", "run": "./check-new.sh"}), "allowed"),
    ("bare name from a job default directory", _doc({"run": "./verify.sh"}, defaults={"run": {"working-directory": "scripts"}}), "caught"),
    ("underscore name", _doc({"run": "scripts/check_thing.sh"}), "caught"),
    ("name outside the glob", _doc({"run": "scripts/verify-thing.sh"}), "caught"),
    ("name without .sh", _doc({"run": "scripts/check-new"}), "caught"),
    ("second command in a multi-line run", _doc({"run": "scripts/check-new.sh\nscripts/verify.sh"}), "caught"),
    ("github.workspace prefix", _doc({"run": "${{ github.workspace }}/scripts/verify.sh"}), "caught"),
    ("GITHUB_WORKSPACE prefix", _doc({"run": "$GITHUB_WORKSPACE/scripts/verify.sh"}), "caught"),
    ("quoted PWD prefix", _doc({"run": '"$PWD/scripts/verify.sh"'}), "caught"),
    ("cd into scripts", _doc({"run": "cd scripts && ./verify.sh"}), "caught"),
    ("workspace working-directory", _doc({"working-directory": "${{ github.workspace }}/scripts", "run": "./verify.sh"}), "caught"),
]


@pytest.mark.parametrize("doc,expected", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_a_ci_step_is_a_check_or_a_listed_non_check(doc, expected):
    problems = _problems(_ci_scripts(doc))
    if expected == "caught":
        assert problems
    else:
        assert not problems, problems


def test_the_collector_finds_scripts_in_ci():
    # Guards the collector: an empty set would make the tests below pass for nothing.
    assert _all_ci_scripts(ROOT)


def test_every_script_ci_runs_is_a_check_or_a_listed_non_check():
    # Passes on the base as well: it guards CI steps added later, not the glob itself.
    assert not _problems(_all_ci_scripts(ROOT))


def test_every_script_ci_runs_exists():
    for rel in sorted(_all_ci_scripts(ROOT)):
        assert (ROOT / rel).is_file(), f"CI runs {rel}, which does not exist"


def test_every_listed_non_check_is_still_run_by_ci():
    scripts = _all_ci_scripts(ROOT)
    for rel in NOT_CHECKS:
        assert rel in scripts, f"{rel} is listed as a non-check but no CI step runs it"


def test_prepush_runs_every_check_script_through_the_glob():
    prepush = (ROOT / "scripts" / "prepush.sh").read_text(encoding="utf-8")
    # The glob must be the input of the loop that runs the checks, not a hand-written list or a message.
    loop_input = re.compile(r"done < <\(.*" + re.escape(GLOB) + r".*\)")
    assert loop_input.search(prepush), f"scripts/prepush.sh must run every {GLOB} by glob, not a hand-written list"
