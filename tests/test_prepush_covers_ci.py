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
    "test.sh": "the test runner; prepush runs the related tests through it",
    "fail-to-pass.sh": "needs the PR body or an open PR; prepush runs it only when one of those exists",
}
CHECK_GLOB = "check-*.sh"
QUOTES = "'\""


def _words_ending_in_sh(run: str) -> set[str]:
    """Basenames of every word of a `run` that ends in .sh once quotes are stripped.

    No path modelling: a prefix, `$VAR`, `${{ }}`, `cd` and working-directory do not matter, only the basename.
    """
    names = set()
    for word in run.split():
        word = word.strip(QUOTES + ";&|()")
        if word.endswith(".sh"):
            names.add(word.rsplit("/", 1)[-1])
    return names


def _step_label(node: dict, run: str) -> str:
    return node.get("name") or run.strip().splitlines()[0]


def _walk(node, source: str, found: dict[str, list[str]]) -> None:
    """Collect {basename: [where it is run]} from every `run` of a workflow or composite action."""
    if isinstance(node, dict):
        if isinstance(node.get("run"), str):
            for name in _words_ending_in_sh(node["run"]):
                found.setdefault(name, []).append(f"{source}: step '{_step_label(node, node['run'])}'")
        for value in node.values():
            _walk(value, source, found)
    elif isinstance(node, list):
        for item in node:
            _walk(item, source, found)


def _ci_scripts(doc, source: str = "workflow") -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    _walk(doc, source, found)
    return found


def _ci_files(root: Path) -> list[Path]:
    workflows = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    actions = sorted((root / ".github" / "actions").glob("*/action.y*ml"))
    return workflows + actions


def _all_ci_scripts(root: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in _ci_files(root):
        for name, where in _ci_scripts(yaml.safe_load(path.read_text(encoding="utf-8")), str(path.relative_to(root))).items():
            found.setdefault(name, []).extend(where)
    return found


def _problems(scripts: dict[str, list[str]]) -> list[str]:
    return [
        f"{'; '.join(where)} runs {name}, which prepush.sh does not match with scripts/{CHECK_GLOB} and which is not a listed non-check"
        for name, where in sorted(scripts.items())
        if not fnmatch.fnmatch(name, CHECK_GLOB) and name not in NOT_CHECKS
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
    ("word without .sh is out of scope", _doc({"run": "scripts/check-new"}), "allowed"),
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
    for name, where in sorted(_all_ci_scripts(ROOT).items()):
        assert (ROOT / "scripts" / name).is_file(), f"{'; '.join(where)} runs {name}, which is not in scripts/"


def test_a_ci_script_missing_from_scripts_is_reported():
    # The same check on a made-up step, so the test above cannot pass by finding nothing to look at.
    missing = _ci_scripts(_doc({"name": "Typo", "run": "scripts/chek-typo.sh"}), "w.yml")
    assert [n for n in missing if not (ROOT / "scripts" / n).is_file()] == ["chek-typo.sh"]


def test_the_problem_names_the_file_and_the_step():
    problems = _problems(_ci_scripts(_doc({"name": "Verify", "run": "scripts/verify.sh"}), "w.yml"))
    assert problems and "w.yml" in problems[0] and "Verify" in problems[0]


def test_every_listed_non_check_is_still_run_by_ci():
    scripts = _all_ci_scripts(ROOT)
    for name in NOT_CHECKS:
        assert name in scripts, f"{name} is listed as a non-check but no CI step runs it"


def test_prepush_runs_every_check_script_through_the_glob():
    prepush = (ROOT / "scripts" / "prepush.sh").read_text(encoding="utf-8")
    # The glob must be the input of the loop that runs the checks, not a hand-written list or a message.
    loop_input = re.compile(r"done < <\(.*" + re.escape(GLOB) + r".*\)")
    assert loop_input.search(prepush), f"scripts/prepush.sh must run every {GLOB} by glob, not a hand-written list"
