"""The suite does not depend on the login of the machine it runs on: CI sets GH_TOKEN for the pytest step, and a
developer may have GITHUB_TOKEN. The start environment is read from /proc/self/environ, which monkeypatch.delenv does
not change, so the conftest hides the names of the forge tokens there."""

from moshpit import startup


def test_a_github_token_of_the_machine_is_not_in_the_start_env_of_a_test():
    assert not set(startup.GITHUB_TOKEN_NAMES) & startup.start_env_names()


def test_a_test_can_still_name_its_own_start_env(monkeypatch):
    monkeypatch.setattr(startup, "start_env_names", lambda: {"GH_TOKEN", "PATH"})
    assert startup.start_env_names() == {"GH_TOKEN", "PATH"}
