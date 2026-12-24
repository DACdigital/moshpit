"""The filter check of a task folder that has its own git dir: plain file reads, no git in the folder."""

import os
import subprocess

import pytest

from moshpit import gitsafe, sandbox
from moshpit.flow import takeover
from moshpit.gates.errors import GateError
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_takeover_points import Task

FAKE = "*.cfg filter=fake\n"
LFS = "*.big filter=lfs\n"


@pytest.fixture
def folder(repo):
    return WorktreeManager(repo).create_own("T-1").path


def check(repo, folder):
    gitsafe.check_filters(repo, "main", "task/T-1", folder, own=True)


def refused(repo, folder, match):
    with pytest.raises(GateError, match=match) as e:
        check(repo, folder)
    assert e.value.code == "GIT_FILTER_REFUSED"


def lfs_in_project(repo):
    for key, value in (("required", "true"), ("process", "git-lfs filter-process")):
        run_git(repo, "config", f"filter.lfs.{key}", value)


def test_a_clean_folder_starts_and_no_git_runs_in_it(repo, folder, monkeypatch):
    real, seen = subprocess.run, []

    def spy(argv, *args, **kwargs):
        seen.append(" ".join(map(str, [*argv, kwargs.get("cwd"), *(kwargs.get("env") or {}).values()])))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    check(repo, folder)

    assert seen and not [call for call in seen if str(folder) in call]


@pytest.mark.parametrize("where", ["", "sub", "ignored", "a repository inside"])
def test_a_filter_named_in_the_folder_is_refused(repo, folder, where):
    at = folder / where
    at.mkdir(exist_ok=True)
    if where == "ignored":
        (folder / ".gitignore").write_text("ignored/\n")
    if where == "a repository inside":
        run_git(at, "init", "-q")
    (at / ".gitattributes").write_text(FAKE)

    refused(repo, folder, "`fake`, named in `.*gitattributes` in the task folder")


def test_a_filter_named_in_the_info_attributes_of_the_folder_is_refused(repo, folder):
    (folder / ".git" / "info").mkdir(exist_ok=True)
    (folder / ".git" / "info" / "attributes").write_text(FAKE)

    refused(repo, folder, "`.git/info/attributes` of the task folder")


def test_the_config_of_the_folder_is_not_read(repo, folder, tmp_path):
    (tmp_path / "mine").write_text(FAKE)
    run_git(folder, "config", "core.attributesFile", str(tmp_path / "mine"))
    run_git(folder, "config", "attr.tree", "main")

    check(repo, folder)


def test_git_lfs_named_only_in_the_folder_is_refused_also_when_the_project_has_it(repo, folder):
    lfs_in_project(repo)
    (folder / ".gitattributes").write_text(LFS)

    refused(repo, folder, "`lfs`, named in `.gitattributes` in the task folder and on no branch")


def test_git_lfs_that_main_names_goes_by_the_project(repo, folder):
    lfs_in_project(repo)
    (repo / ".gitattributes").write_text(LFS)
    run_git(repo, "add", ".gitattributes")
    run_git(repo, "commit", "-q", "-m", "lfs")
    (folder / ".gitattributes").write_text(LFS)

    check(repo, folder)


def test_the_git_dir_of_the_folder_is_not_walked(repo, folder):
    (folder / ".git" / ".gitattributes").write_text(FAKE)  # git reads no such file

    check(repo, folder)


def test_a_folder_that_is_gone_is_not_a_reason_to_refuse(repo, folder, tmp_path):
    folder.rename(tmp_path / "gone")

    check(repo, folder)


def test_links_are_not_followed(repo, folder, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / ".gitattributes").write_text(FAKE)
    (folder / ".gitattributes").symlink_to(tmp_path / "out" / ".gitattributes")
    (folder / "linked").symlink_to(tmp_path / "out")

    check(repo, folder)


@pytest.mark.parametrize("odd", ["too large", "a pipe", "a folder that cannot be listed", "a linked git dir info",
                                 "a link in place of the folder"])
def test_what_cannot_be_read_is_refused(repo, folder, tmp_path, odd):
    if odd == "too large":
        (folder / ".gitattributes").write_text("#" * 1_000_001)
    elif odd == "a pipe":
        os.mkfifo(folder / ".gitattributes")
    elif odd == "a folder that cannot be listed":
        if os.geteuid() == 0:
            pytest.skip("root reads every folder")
        (folder / "closed").mkdir(mode=0)
    elif odd == "a linked git dir info":
        (tmp_path / "info").mkdir()
        (folder / ".git" / "info").rename(tmp_path / "was")
        (folder / ".git" / "info").symlink_to(tmp_path / "info")
    else:
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path / "moved")

    refused(repo, folder, "cannot read")


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
@pytest.mark.parametrize("text", [FAKE, LFS])
def test_a_commit_of_what_only_the_index_held_is_not_taken_over(repo, folder, conn, tmp_path, text):
    was = run_git(repo, "rev-parse", "task/T-1")
    (folder / ".gitattributes").write_text(text)
    run_git(folder, "add", ".gitattributes")
    (folder / ".gitattributes").unlink()
    check(repo, folder)  # the start cannot see it
    run_git(folder, "-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-q", "-m", "attributes")
    project = {"id": "toy", "repo_path": str(repo), "main_branch": "main"}

    with pytest.raises(takeover.TakeoverRefused, match="`.gitattributes` on `task/T-1`") as e:
        takeover.take_over(conn, None, project, "T-1", folder, data_dir=tmp_path / "data")

    assert e.value.category == "git_filter"
    assert run_git(repo, "rev-parse", "task/T-1") == was


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
def test_a_run_of_a_task_with_its_own_folder_is_checked_at_its_start(manual):  # noqa: F811
    t = Task(manual)
    (t.folder / ".gitattributes").write_text(FAKE)

    with pytest.raises(GateError) as e:
        t.f.c.portal.call(t.flow.start_review, "demo", t.id)

    assert e.value.code == "GIT_FILTER_REFUSED" and "in the task folder" in e.value.message
