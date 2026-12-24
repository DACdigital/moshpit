"""The AppArmor setup the README gives for Ubuntu allows bubblewrap only, and CI runs exactly those commands."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "packaging" / "apparmor" / "moshpit-bwrap"
# The jobs that test on a runner's own system. The git matrix runs as root in a container and cannot load a profile.
STILL_ON = 'test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1'
JOBS = [("tests.yml", "pytest"), ("fail-to-pass.yml", "fail-to-pass"), ("tests.yml", "apparmor-profile")]


def readme_commands(part: int = 0) -> list[str]:
    """The command blocks of the README part: 0 sets up, 1 undoes."""
    section = (ROOT / "README.md").read_text().split("\n### Linux sandbox\n")[1].split("\n### ")[0]
    blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
    assert len(blocks) == 2, "the Linux sandbox part of the README gives the setup and how to undo it"
    return blocks[part].strip().splitlines()


def script(workflow: str, job: str) -> list[str]:
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())["jobs"][job]["steps"]
    return [line for step in steps for line in step.get("run", "").splitlines()]


def test_the_profile_names_bubblewrap_and_nothing_else():
    rules = [line.strip() for line in PROFILE.read_text().splitlines() if line.strip() and not line.startswith("#")]

    assert rules == ["abi <abi/4.0>,", "include <tunables/global>", "profile bwrap /usr/bin/bwrap flags=(unconfined) {",
                     "userns,", "include if exists <local/bwrap>", "}"]


def test_no_readme_command_turns_the_protection_off_for_the_system():
    commands = "\n".join(readme_commands())

    assert "packaging/apparmor/moshpit-bwrap" in commands
    assert "sysctl" not in commands and "/proc/sys" not in commands and "teardown" not in commands


def test_ci_sets_the_sandbox_up_with_the_readme_commands_alone():
    wanted = readme_commands()
    for workflow, job in JOBS:
        lines = script(workflow, job)
        assert any(lines[i:i + len(wanted)] == wanted for i in range(len(lines))), (workflow, job)
        checks = [line for line in lines if line.split("  #")[0] == STILL_ON]
        assert checks, (workflow, job)
        others = [line for line in lines if line not in wanted + readme_commands(1) + checks
                  and re.search(r"sysctl -w|apparmor_parser|apparmor_restrict_unprivileged_userns", line)]
        assert not others, (workflow, job, others)


def test_the_readme_says_what_is_given_up_before_the_commands_and_ci_runs_the_undo():
    readme = (ROOT / "README.md").read_text()
    cost = ("These commands give up a protection: Ubuntu blocks user namespaces for most programs by default, and "
            "afterwards any program on this computer can get them by starting `bwrap`.")
    assert cost in readme and readme.index(cost) < readme.index(readme_commands()[0])
    undo = readme_commands(1)
    assert undo[0].endswith("-R /etc/apparmor.d/moshpit-bwrap")  # both profiles are named bwrap: ours goes first
    lines = script("tests.yml", "apparmor-profile")
    assert any(lines[i:i + len(undo)] == undo for i in range(len(lines)))
