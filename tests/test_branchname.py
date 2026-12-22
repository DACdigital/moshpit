"""One rule for a main branch name, used by `moshpit init` and by the push mirror."""

import subprocess
from pathlib import Path

import pytest

from moshpit import mirror
from moshpit.template import NoBranch, check_branch_name, init_branch

ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _repo(path: Path, branch: str) -> Path:
    path.mkdir()
    for args in (["init", "-q", "-b", branch], ["commit", "-q", "--allow-empty", "-m", "one"]):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env={**ENV, "HOME": str(path)})
    return path


def _data(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return d


GOOD = ["main", "release/2.0", "feature/a-b_c.d", "_x", "tasks", "a/task", "Task", "x" * 200]


@pytest.mark.parametrize("name", GOOD)
def test_a_good_main_branch_works_in_init_and_in_create(name, tmp_path):
    check_branch_name(tmp_path, name)
    data = _data(tmp_path)
    mirror.create(data, "toy", name, repo_path=None)
    assert mirror.status(data, "toy", name).state == "ok"


@pytest.mark.parametrize("name", ["x" * 201, "a/" * 100 + "b"], ids=["one-part", "many-parts"])
def test_a_name_over_200_characters_is_refused_by_both_with_the_reason(name, tmp_path):
    with pytest.raises(NoBranch, match="longer than 200 characters"):
        check_branch_name(tmp_path, name)
    with pytest.raises(mirror.MirrorUnavailable, match="longer than 200 characters") as e:
        mirror.create(_data(tmp_path), "toy", name, repo_path=None)
    assert e.value.category == "long_main_branch"


@pytest.mark.parametrize("name", [None, 5, b"main"])
def test_a_main_branch_that_is_not_text_is_a_bad_name(name, tmp_path):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror.create(_data(tmp_path), "toy", name, repo_path=None)
    assert e.value.category == "bad_main_branch"


def test_init_records_a_slash_branch(tmp_path):
    assert init_branch(_repo(tmp_path / "r", "release/2.0")) == "release/2.0"


BAD = ["", "-x", "a b", "é", "a\n", "a\0", "a~b", "a..b", "a//b", "/a", "a/", ".a", "a/.b", "a.lock",
       "a.lock/b", "a.", "HEAD"]
TASK = ["task", "task/a", "task/a/b"]


@pytest.mark.parametrize("name", BAD + TASK)
def test_a_refused_main_branch_is_refused_by_init_and_by_create(name, tmp_path):
    with pytest.raises(NoBranch) as said:
        check_branch_name(tmp_path, name)
    data = _data(tmp_path)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror.create(data, "toy", name, repo_path=None)
    assert e.value.category == ("task_main_branch" if name in TASK else "bad_main_branch")
    assert ("task" in str(said.value)) == ("task" in str(e.value)) == (name in TASK)
    assert not (data / "mirrors").exists()
