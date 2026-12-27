"""A failed git call names the git command, also when `-c` settings come before it: the text reaches a person."""

import pytest

from moshpit.flow import gitio
from moshpit.gates.errors import GateError


@pytest.mark.parametrize("settings", [[], ["-c", "user.name=t"], ["-c", "user.name=t", "-c", "user.email=t@t.invalid"]],
                         ids=["none", "one", "two"])
def test_the_error_names_the_git_command(repo, settings):
    with pytest.raises(GateError) as e:
        gitio.git(repo, *settings, "commit", "-q", "-m", "nothing is staged")
    assert e.value.message.startswith("git commit failed: ")
    assert gitio.clean_error(e.value, repo) == "git commit failed"
