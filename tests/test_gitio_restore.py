"""gitio.restore_file and head_blob against a real git repo. A file git has committed is never restored or deleted;
a git error is not "not in HEAD"."""

import os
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


# HEAD states. Only an unborn branch means "no commit yet"; every other failure means "unknown": the file is kept.

def _branch(repo: Path) -> str:
    return _git(repo, "symbolic-ref", "--short", "HEAD").strip()


def test_restore_file_keeps_a_committed_file_when_the_branch_ref_is_garbage(repo):
    _commit(repo, b"1\n")
    (repo / ".git" / "refs" / "heads" / _branch(repo)).write_text("garbage\n")
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)
    assert gitio.restore_file(repo, REL, None) is False  # unknown: never deleted
    assert (repo / REL).read_bytes() == b"1\n"
    assert gitio.restore_file(repo, REL, b"0\n") is False  # unknown: never put back
    assert (repo / REL).read_bytes() == b"1\n"


def test_an_unborn_branch_holds_nothing_and_a_new_file_is_removed(tmp_path):
    _git(tmp_path, "init", "-q")
    assert gitio.head_blob(tmp_path, REL) is None
    _write(tmp_path, b"1\n")
    assert gitio.restore_file(tmp_path, REL, None) is True
    assert not (tmp_path / REL).exists()


def test_a_file_committed_on_another_branch_is_kept_on_an_unborn_branch(repo):
    _commit(repo, b"1\n")
    _git(repo, "checkout", "-q", "--orphan", "fresh")  # the index still holds the file
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"


def test_a_failing_ls_files_on_an_unborn_branch_keeps_the_file(repo):
    _commit(repo, b"1\n")
    _git(repo, "checkout", "-q", "--orphan", "fresh")
    (repo / ".git" / "index").write_bytes(b"garbage, not an index")  # ls-files now exits 128
    assert gitio.restore_file(repo, REL, None) is False
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)
    assert (repo / REL).read_bytes() == b"1\n"


def test_a_glob_name_does_not_match_a_tracked_file_on_an_unborn_branch(repo):
    (repo / "ab").write_text("x\n")
    _git(repo, "add", "--", "ab")
    _git(repo, "commit", "-q", "-m", "ab")
    _git(repo, "checkout", "-q", "--orphan", "fresh")  # the index still holds ab
    (repo / "a*").write_text("new\n")  # untracked
    assert gitio.restore_file(repo, "a*", None) is True
    assert not (repo / "a*").exists()
    assert (repo / "ab").exists()


@pytest.mark.parametrize("name", ["a*b", "c[x]", "q?"])
def test_a_tracked_file_with_glob_characters_is_kept_on_an_unborn_branch(repo, name):
    (repo / name).write_text("1\n")
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", "glob")
    _git(repo, "checkout", "-q", "--orphan", "fresh")
    assert gitio.restore_file(repo, name, None) is False
    assert (repo / name).read_text() == "1\n"


def test_a_detached_head_at_a_valid_commit_is_read(repo):
    _commit(repo, b"1\n")
    _git(repo, "checkout", "-q", "--detach")
    assert gitio.head_blob(repo, REL) == b"1\n"
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"
    _write(repo, b"2\n")
    assert gitio.restore_file(repo, REL, b"1\n") is True  # not committed: put back
    assert (repo / REL).read_bytes() == b"1\n"


def test_a_detached_head_with_a_garbage_value_keeps_the_file(repo, monkeypatch):
    # git skips a .git whose HEAD is garbage and keeps walking up: with a basetemp inside a worktree that
    # walk would find the worktree's own .git and answer for the wrong repository. The ceiling stops the
    # walk at this test's own directory, so git can only ever answer for `repo` — and cannot.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(repo.parent))
    _commit(repo, b"1\n")
    (repo / ".git" / "HEAD").write_text("garbage\n")
    # git no longer sees a repository here: the answer is unknown
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"


def test_a_branch_ref_to_a_missing_object_keeps_the_file(repo):
    _commit(repo, b"1\n")
    (repo / ".git" / "refs" / "heads" / _branch(repo)).write_text("1" * 40 + "\n")
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"


def test_a_symbolic_head_to_a_ref_outside_refs_heads_is_not_unborn(repo):
    _commit(repo, b"1\n")
    (repo / ".git" / "HEAD").write_text("ref: refs/foo/bar\n")
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(repo, REL)
    assert gitio.restore_file(repo, REL, None) is False
    assert (repo / REL).read_bytes() == b"1\n"


def test_restore_file_keeps_the_file_when_snapshot_fails(repo):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    _commit(repo, b"1\n")
    _write(repo, b"2\n")
    (repo / REL).chmod(0o000)
    try:
        assert gitio.restore_file(repo, REL, b"1\n") is False  # cannot say what is there: kept
    finally:
        (repo / REL).chmod(0o644)
    assert (repo / REL).read_bytes() == b"2\n"


def test_head_blob_raises_when_git_cannot_run_here(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(gitio.GitReadError):
        gitio.head_blob(tmp_path, REL)
