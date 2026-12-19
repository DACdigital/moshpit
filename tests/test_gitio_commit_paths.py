"""commit_paths against a real git repo: a path is the file of that name, never a glob pattern."""

import subprocess
from pathlib import Path

import pytest

from moshpit.flow import gitio


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def test_a_path_that_looks_like_a_glob_commits_only_that_file(repo):
    (repo / "a*").write_text("star-1\n")
    (repo / "ab").write_text("plain-1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "a*").write_text("star-2\n")
    (repo / "ab").write_text("plain-2\n")
    sha = gitio.commit_paths(repo, ["a*"], "note")
    assert sha
    assert _git(repo, "show", "--name-only", "--format=", sha).split() == ["a*"]
    assert _git(repo, "show", f"{sha}:a*").strip() == "star-2"
    assert _git(repo, "show", f"{sha}:ab").strip() == "plain-1"  # ab was not committed
    assert _git(repo, "status", "--porcelain") == " M ab\n"  # its change stays in the working tree