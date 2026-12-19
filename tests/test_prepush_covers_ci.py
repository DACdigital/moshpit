"""Every scripts/check-*.sh that a CI workflow runs is also run by scripts/prepush.sh."""

import fnmatch
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
GLOB = "scripts/check-*.sh"
CHECK_CALL = re.compile(r"scripts/check[-_][^\s\"'`;&|)]*")


def _ci_check_scripts(root: Path) -> set[str]:
    """The scripts/check* names in the `run` of any step of any workflow."""
    found: set[str] = set()
    for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
        doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                run = step.get("run")
                if isinstance(run, str):
                    found.update(CHECK_CALL.findall(run))
    return found


def test_the_collector_finds_check_scripts_in_ci():
    # Guards the collector: an empty set would make the tests below pass for nothing.
    assert _ci_check_scripts(ROOT)


def test_every_check_script_ci_runs_exists_and_matches_the_glob():
    scripts = _ci_check_scripts(ROOT)
    for rel in sorted(scripts):
        assert (ROOT / rel).is_file(), f"CI runs {rel}, which does not exist"
        assert fnmatch.fnmatch(rel, GLOB), f"CI runs {rel}, which prepush.sh does not match with {GLOB}"


def test_prepush_runs_every_check_script_through_the_glob():
    prepush = (ROOT / "scripts" / "prepush.sh").read_text(encoding="utf-8")
    # The glob must be the input of the loop that runs the checks, not a hand-written list or a message.
    loop_input = re.compile(r"done < <\(.*" + re.escape(GLOB) + r".*\)")
    assert loop_input.search(prepush), f"scripts/prepush.sh must run every {GLOB} by glob, not a hand-written list"
