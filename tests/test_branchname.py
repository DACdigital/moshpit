"""One rule for a main branch name, used by `moshpit init` and by the push mirror."""

import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror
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


GOOD = ["main", "release/2.0", "feature/a-b_c.d", "feature_x", "a-b.c", "tasks", "a/task", "Task", "x" * 200]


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


PARTS = ["main", "release/2.0", "feature_x", "a-b.c", "v1.x_", "a/b-/c", "_x", "release/_y", "release/-x", "v1._x",
         "v1.-x", "-x", ".a", "a.", "a..b", "a//b", "/a", "a b", "é", ""]


@pytest.mark.parametrize("name", PARTS)
def test_the_name_rule_and_the_runners_ref_rule_give_the_same_answer(name, tmp_path):
    """A main branch init accepts must be one that moshpit's git can name."""
    data = _data(tmp_path)
    m = mirror.create(data, "toy", "main", repo_path=None)
    try:
        gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[f"refs/heads/{name}"])
        runner = True
    except gitsafe.ArgRefused:
        runner = False
    shared = True
    try:
        check_branch_name(tmp_path, name)
    except NoBranch:
        shared = False
    # the runner also takes a ref prefix with a slash at its end, which is no branch name
    assert shared == (runner and not name.endswith("/"))


@pytest.mark.parametrize("name", ["_x", "release/-x", "a b"])
def test_the_refusal_says_how_a_part_must_start(name, tmp_path):
    with pytest.raises(NoBranch, match="start with a letter or digit"):
        check_branch_name(tmp_path, name)
    with pytest.raises(mirror.MirrorUnavailable, match="start with a letter or digit"):
        mirror.create(_data(tmp_path), "toy", name, repo_path=None)


def test_init_records_a_slash_branch(tmp_path):
    assert init_branch(_repo(tmp_path / "r", "release/2.0")) == "release/2.0"


BAD = ["", "-x", "a b", "é", "a\n", "a\0", "a~b", "a..b", "a//b", "/a", "a/", ".a", "a/.b", "a.lock",
       "a.lock/b", "a.", "HEAD",
       "_x", "release/_y", "release/-x", "v1._x", "v1.-x"]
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
