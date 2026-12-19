"""core.sharedrepository: git reads it with its own permission parser (octal first, then a boolean), so a boolean
check is wrong for it. Only an unset key, `false`, `umask` and `0` are allowed: every other value can make refs and
objects group or world writable, or make git die printing the value."""

import re
import subprocess

import pytest

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import URL, go, rows, sx, task_commit  # noqa: F401  (fixtures and helpers)

KEY = {"key": "~/.ssh/FAKE"}
KEY_NAME = "core.sharedrepository"

ACCEPTED = ["false", "umask", "0"]
REFUSED = ["true", "group", "all", "world", "everybody", "1", "2", "0640", "0660", "0644", "0600", "0666", "0400",
           "0200", "07777", "777", "-1", "UMASK", "False", "FALSE", "Group", "0o640", " 0640", "0640 ", "", "yes",
           "on", "8", "00", "0x0", "+0", "-0", " 0", "0 "]


@pytest.mark.parametrize("value", ACCEPTED)
def test_an_allowed_sharedrepository_value_passes(sx, value):
    run_git(sx.repo, "config", KEY_NAME, value)
    assert push._config_problem(sx.repo, push._env(KEY)) is None


def test_an_unset_sharedrepository_passes(sx):
    assert push._config_problem(sx.repo, push._env(KEY)) is None


@pytest.mark.parametrize("value", REFUSED, ids=[repr(v) for v in REFUSED])
def test_any_other_sharedrepository_value_is_refused_without_the_value(sx, value):
    run_git(sx.repo, "config", KEY_NAME, value)
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem is not None and "not allowed" in problem, problem
    assert "core.* key, id " in problem
    if value.strip():
        assert not re.search(rf"(?<!\w){re.escape(value)}(?!\w)", problem.rsplit(", id", 1)[0]), problem


def test_sharedrepository_with_no_value_is_refused(sx):
    with open(sx.repo / ".git" / "config", "a") as f:
        f.write("[core]\n\tsharedrepository\n")  # no "=": git reads it as group
    assert "not allowed" in push._config_problem(sx.repo, push._env(KEY))


@pytest.mark.parametrize("value", ACCEPTED)
def test_an_allowed_value_gives_a_new_ref_no_world_write_bit(sx, value):
    run_git(sx.repo, "config", KEY_NAME, value)
    assert push._config_problem(sx.repo, push._env(KEY)) is None
    subprocess.run(["sh", "-c", 'umask 022 && git -C "$0" update-ref refs/heads/newref HEAD', str(sx.repo)], check=True)
    ref = sx.repo / ".git" / "refs" / "heads" / "newref"
    assert ref.stat().st_mode & 0o002 == 0
    assert ref.stat().st_mode & 0o600 == 0o600


@pytest.mark.parametrize("value", ["0666", "group"])
def test_control_a_refused_value_does_change_the_mode_of_a_new_ref(sx, value):
    """Shows the check above can fail: with a refused value, real git makes the new ref group or world writable."""
    run_git(sx.repo, "config", KEY_NAME, value)
    assert push._config_problem(sx.repo, push._env(KEY)) is not None
    subprocess.run(["sh", "-c", 'umask 022 && git -C "$0" update-ref refs/heads/newref HEAD', str(sx.repo)], check=True)
    ref = sx.repo / ".git" / "refs" / "heads" / "newref"
    assert ref.stat().st_mode & 0o022 != 0, "umask 022 would have removed both bits"

