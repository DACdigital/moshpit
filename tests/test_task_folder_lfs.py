"""git-lfs in a task folder with its own `.git`. The sandbox is real; git-lfs is a stand-in that reads the same
pointers and prints the same lines. The host starts no git-lfs at all."""

import hashlib
import os
import shutil

import pytest

from moshpit import gitsafe
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.conftest import run_git

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

STAND_IN = """#!/usr/bin/python3
import os, subprocess, sys
def read_only(folder):
    try:
        open(os.path.join(folder, "written-by-git-lfs"), "x").close()
    except OSError:
        return
    sys.exit("the project can be written: " + folder)
def git(*args):
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout
git_dir = git("rev-parse", "--absolute-git-dir").decode().strip()
top = git("rev-parse", "--show-toplevel").decode().strip()
objects = open(os.path.join(git_dir, "objects/info/alternates")).read().strip()
project = os.path.dirname(objects)
read_only(objects)
if os.path.isdir(os.path.join(project, "lfs")) and os.listdir(os.path.join(project, "lfs")) != ["objects"]:
    sys.exit("more of the project's LFS folder is shown than its objects")
for path in git("ls-tree", "-r", "-z", "--name-only", "HEAD").decode().split("\\0")[:-1]:
    blob = git("cat-file", "blob", "HEAD:" + path)
    if not blob.startswith(b"version https://git-lfs"):
        continue
    oid = blob.split(b"sha256:")[1].split()[0].decode()
    target = os.path.join(top, path)
    source = os.path.join(project, "lfs/objects", oid[:2], oid[2:4], oid)
    if sys.argv[1] == "checkout" and os.path.exists(source):
        read_only(os.path.dirname(source))
        with open(source, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
    elif sys.argv[1] == "ls-files":
        print(oid[:10], "-" if open(target, "rb").read() == blob else "*", path)
"""


def pointer(content):
    oid = hashlib.sha256(content).hexdigest()
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n", oid


def add_lfs_file(repo, name, content, *, stored=True):
    """Commit a pointer, as git-lfs does, and keep the content in the project's LFS objects."""
    text, oid = pointer(content)
    (repo / name).write_text(text)
    off = [a for key in ("clean=", "smudge=", "process=", "required=false") for a in ("-c", f"filter.lfs.{key}")]
    run_git(repo, *off, "add", name)
    run_git(repo, *off, "commit", "-qm", name)
    if stored:
        folder = repo / ".git/lfs/objects" / oid[:2] / oid[2:4]
        folder.mkdir(parents=True)
        (folder / oid).write_bytes(content)
    return text


def install(repo, smudge="git-lfs smudge -- %f", process="git-lfs filter-process"):
    for key, value in (("clean", "git-lfs clean -- %f"), ("smudge", smudge), ("process", process)):
        run_git(repo, "config", f"filter.lfs.{key}", value)
    # The user's own git-lfs setup, set once the files are committed: a host checkout that started it would fail.
    for key, value in (("smudge", "false"), ("process", "false"), ("required", "true")):
        run_git(repo, "config", "--global", f"filter.lfs.{key}", value)


@pytest.fixture
def lfs_repo(repo, tmp_path, monkeypatch, user_config):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git-lfs").write_text(STAND_IN)
    (bin_dir / "git-lfs").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    run_git(repo, "add", ".gitattributes")
    run_git(repo, "commit", "-qm", "attributes")
    return repo


@pytest.mark.parametrize("skip", ["", " --skip"])
def test_the_folder_has_the_content_and_names_what_the_project_does_not_have(lfs_repo, skip):
    add_lfs_file(lfs_repo, "a.bin", b"real content\n")
    gone = add_lfs_file(lfs_repo, "with space.bin", b"never fetched\n", stored=False)
    install(lfs_repo, f"git-lfs smudge{skip} -- %f", f"git-lfs filter-process{skip}")
    (lfs_repo / ".git/lfs/tmp").mkdir()  # not to be shown in the sandbox
    before = {p: p.read_bytes() for p in (lfs_repo / ".git/lfs").rglob("*") if p.is_file()}
    wt = WorktreeManager(lfs_repo).create_own("T-1")
    assert (wt.path / "a.bin").read_bytes() == b"real content\n"
    assert (wt.path / "with space.bin").read_text() == gone and wt.lfs_missing == ("with space.bin",)
    config = (wt.path / ".git/config").read_text()
    for line in ("smudge = git-lfs smudge -- %f", "process = git-lfs filter-process", "required = true"):
        assert line in config
    assert {p: p.read_bytes() for p in (lfs_repo / ".git/lfs").rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("kept", ["clean", "process"])
def test_every_setup_that_a_run_starts_with_is_filled(lfs_repo, kept):
    add_lfs_file(lfs_repo, "a.bin", b"real content\n")
    install(lfs_repo)
    run_git(lfs_repo, "config", "filter.lfs.required", "true")
    for key in {"clean", "smudge", "process"} - {kept}:
        run_git(lfs_repo, "config", "--unset", f"filter.lfs.{key}")
    gitsafe.check_filters(lfs_repo, "main")  # a run starts
    wt = WorktreeManager(lfs_repo).create_own("T-1")
    assert (wt.path / "a.bin").read_bytes() == b"real content\n" and wt.lfs_missing == ()
    assert "process = git-lfs filter-process" in (wt.path / ".git/config").read_text()


@pytest.mark.parametrize("by_the_user", [False, True])
def test_without_git_lfs_in_the_project_nothing_is_written(lfs_repo, by_the_user):
    text = add_lfs_file(lfs_repo, "a.bin", b"real content\n")
    if by_the_user:  # `git lfs install` as most users have it: it is not the project's setup
        install(lfs_repo)
        run_git(lfs_repo, "config", "--remove-section", "filter.lfs")
    wt = WorktreeManager(lfs_repo).create_own("T-1")
    assert (wt.path / "a.bin").read_text() == text and wt.lfs_missing == ()
    assert "lfs" not in (wt.path / ".git/config").read_text()


def test_a_missing_file_with_a_line_break_in_its_name_is_named_whole(lfs_repo):
    add_lfs_file(lfs_repo, "y\nfoo -", b"never fetched\n", stored=False)
    install(lfs_repo)
    assert WorktreeManager(lfs_repo).create_own("T-1").lfs_missing == ("y\nfoo -",)


@pytest.mark.parametrize("fails", ["git lfs checkout", "git config"])
def test_a_step_of_the_fill_that_fails_leaves_no_task_folder(lfs_repo, tmp_path, monkeypatch, fails):
    add_lfs_file(lfs_repo, "a.bin", b"real content\n")
    install(lfs_repo)
    if fails == "git config":
        monkeypatch.setattr(gitsafe, "LFS_ENTRIES", (("not a key", "x"),))
    else:
        (tmp_path / "bin" / "git-lfs").write_text("#!/bin/sh\necho broken >&2\nexit 1\n")
    with pytest.raises(WorktreeError, match=f"{fails} failed"):
        WorktreeManager(lfs_repo).create_own("T-1")
    assert not (lfs_repo / ".worktrees/T-1").exists()
    assert run_git(lfs_repo, "for-each-ref", "refs/moshpit", "refs/heads/task") == ""
