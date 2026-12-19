"""gitio.restore_file and head_blob against a real git repo. A file git has committed is never restored or deleted;
a git error is not "not in HEAD"."""

import subprocess
from pathlib import Path

import pytest

from moshpit.flow import gitio

REL = ".moshpit/design/accepted"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / "readme").write_text("x\n")
    _git(tmp_path, "add", "readme")
    _git(tmp_path, "commit", "-q", "-m", "first")
    return tmp_path


def _write(repo: Path, data: bytes) -> None:
    f = repo / REL
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)


def _commit(repo: Path, data: bytes) -> None:
    _write(repo, data)
    _git(repo, "add", "--", REL)
    _git(repo, "commit", "-q", "-m", "accept", "--", REL)


def _corrupt_head_blob(repo: Path) -> None:
    sha = _git(repo, "rev-parse", f"HEAD:{REL}").strip()
    obj = repo / ".git" / "objects" / sha[:2] / sha[2:]
    obj.chmod(0o644)
    obj.write_bytes(b"not a zlib stream")


def test_restore_file_keeps_a_file_that_head_holds(repo):
    _commit(repo, b"1\n")
    _commit(repo, b"2\n")  # the commit of the new bytes worked
    assert gitio.restore_file(repo, REL, b"1\n") is False
    assert (repo / REL).read_bytes() == b"2\n"
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_restore_file_keeps_a_new_file_that_head_holds(repo):
    _commit(repo, b"1\n")
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_restore_file_puts_back_a_file_git_did_not_commit(repo):
    _commit(repo, b"1\n")
    _write(repo, b"2\n")
    _git(repo, "add", "--", REL)  # staged, commit refused
    assert gitio.restore_file(repo, REL, b"1\n") is True
    assert (repo / REL).read_bytes() == b"1\n"
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_restore_file_removes_a_new_file_git_did_not_commit(repo):
    _write(repo, b"1\n")
    assert gitio.restore_file(repo, REL, None) is True
    assert not (repo / REL).exists()
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_head_blob_tells_absent_from_present(repo):
    assert gitio.head_blob(repo, REL) is None
    _commit(repo, b"1\n")
    assert gitio.head_blob(repo, REL) == b"1\n"


def test_head_blob_of_a_repo_without_commits_is_none(tmp_path):
    _git(tmp_path, "init", "-q")
    assert gitio.head_blob(tmp_path, REL) is None


def test_head_blob_raises_on_a_git_error(repo):
    _commit(repo, b"1\n")
    _corrupt_head_blob(repo)
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)


def test_restore_file_keeps_the_file_when_git_cannot_say_what_head_holds(repo):
    _commit(repo, b"1\n")
    _commit(repo, b"2\n")
    _corrupt_head_blob(repo)
    assert gitio.restore_file(repo, REL, b"1\n") is False  # unknown: never restored
    assert (repo / REL).read_bytes() == b"2\n"


def test_restore_file_keeps_a_new_file_when_git_cannot_say_what_head_holds(repo):
    _commit(repo, b"1\n")
    _corrupt_head_blob(repo)
    assert gitio.restore_file(repo, REL, None) is False  # unknown: never deleted
    assert (repo / REL).read_bytes() == b"1\n"


def test_head_blob_raises_when_git_cannot_run_here(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(tmp_path, REL)
