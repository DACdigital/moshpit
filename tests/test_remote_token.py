"""A token in the address of a git remote: the project reply says that there is one, never what it is."""

import pytest

from tests.conftest import run_git
from tests.test_seats_data_dir import nested  # noqa: F401  (fixture)

SECRET = "FAKE" + "x" * 20


def flag(client) -> bool:
    reply = client.get("/v1/projects/demo")
    assert reply.status_code == 200 and SECRET not in reply.text
    return reply.json()["remote_token"]


@pytest.mark.parametrize("address", [
    f"https://user:{SECRET}@forge.invalid/o/r.git",
    f"https://{SECRET}@forge.invalid/o/r.git",
    f"HTTPS://{SECRET}@forge.invalid:8443/o/r.git",
    f"http://user:p@{SECRET}@forge.invalid/o/r.git",
    f"ssh://git:{SECRET}@forge.invalid/o/r.git",
])
@pytest.mark.parametrize("key", ["remote.origin.url", "remote.my.fork.pushurl", "branch.main.remote", "branch.main.pushRemote",
                                 "submodule.lib.url", "remote.origin.proxy", "http.proxy", "address in the key"])
def test_an_address_with_a_token_is_reported_and_not_shown(nested, repo, key, address):  # noqa: F811
    assert flag(nested) is False
    if key == "address in the key":
        run_git(repo, "config", f"url.{address}.insteadOf", "short:")
    else:
        run_git(repo, "config", key, address)
    assert flag(nested) is True


@pytest.mark.parametrize("address", [
    "git@forge.invalid:o/r.git", "ssh://git@forge.invalid/o/r.git", "https://forge.invalid/o/r.git",
    "https://someone@forge.invalid/o/r.git", "https://someone:@forge.invalid/o/r.git",
    f"https://forge.invalid/o/{SECRET}:x@y.git", f"ssh://{'a-long-user-name-of-a-host'}@forge.invalid/r.git", "/srv/r.git",
])
def test_an_address_without_a_token_is_not_reported(nested, repo, address):  # noqa: F811
    run_git(repo, "config", "remote.origin.url", address)
    assert nested.get("/v1/projects/demo").json()["remote_token"] is False


def test_two_entries_are_not_read_as_one_address(nested, repo):  # noqa: F811
    for host in ("a-forge.invalid", "another-forge.invalid:8443"):
        run_git(repo, "config", f"url.git@{host}:.insteadOf", f"https://{host}")
    assert flag(nested) is False


def test_a_long_value_does_not_hold_up_the_project(nested, repo):  # noqa: F811
    with (repo / ".git" / "config").open("a") as f:  # a pattern that starts again at each `-` runs into the test timeout
        f.write(f'[remote "origin"]\n\turl = {"a-" * 120_000}\n')
    assert flag(nested) is False


def test_the_project_still_loads_when_its_config_cannot_be_read(nested, repo):  # noqa: F811
    run_git(repo, "config", "includeIf.onbranch:x.path", "x.cfg")  # moshpit runs no git in such a repo
    assert flag(nested) is False
    (repo / ".git" / "config").write_text("[broken")
    assert nested.get("/v1/projects/demo").json()["remote_token"] is False
    (repo / ".git").rename(repo / "moved")
    assert nested.get("/v1/projects/demo").json()["remote_token"] is False
