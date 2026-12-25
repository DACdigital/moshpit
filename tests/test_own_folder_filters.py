"""The filter check of a task folder that has its own git dir: plain file reads, no git in the folder."""

import os
import subprocess

import pytest

from moshpit import gitsafe, sandbox
from moshpit.flow import takeover
from moshpit.gates.errors import GateError
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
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


def lfs_in_folder(folder):  # as `create_own` leaves it in a project that has git-lfs
    for key, value in gitsafe.LFS_ENTRIES:
        run_git(folder, "config", f"filter.lfs.{key}", value)


@pytest.mark.parametrize("project_has_it", [True, False])
def test_git_lfs_named_only_in_the_folder_goes_by_the_project(repo, folder, project_has_it):
    (folder / ".gitattributes").write_text(LFS)
    if not project_has_it:
        refused(repo, folder, "`lfs`, named in `.gitattributes` in the task folder. The project's own git config")
        return
    lfs_in_project(repo)
    lfs_in_folder(folder)

    check(repo, folder)


def test_git_lfs_that_main_names_goes_by_the_project(repo, folder):
    lfs_in_project(repo)
    lfs_in_folder(folder)
    (repo / ".gitattributes").write_text(LFS)
    run_git(repo, "add", ".gitattributes")
    run_git(repo, "commit", "-q", "-m", "lfs")
    (folder / ".gitattributes").write_text(LFS)

    check(repo, folder)


@pytest.mark.parametrize("named", ["nowhere", "in the folder"])
def test_a_folder_made_before_the_project_had_git_lfs_is_refused(repo, folder, named):
    lfs_in_project(repo)
    if named == "in the folder":
        (folder / ".gitattributes").write_text(LFS)

    refused(repo, folder, "the task folder has no git-lfs entries")


@pytest.mark.parametrize("key, value", [("required", "false"), ("clean", "cat"), ("process", "cat")])
def test_other_entries_in_the_folder_than_the_git_lfs_ones_are_refused(repo, folder, key, value):
    lfs_in_project(repo)
    lfs_in_folder(folder)
    run_git(folder, "config", f"filter.lfs.{key}", value)

    refused(repo, folder, "the task folder has no git-lfs entries")


def test_a_linked_config_of_the_folder_is_not_followed(repo, folder, tmp_path):
    lfs_in_project(repo)
    lfs_in_folder(folder)
    (folder / ".git" / "config").rename(tmp_path / "config")
    (folder / ".git" / "config").symlink_to(tmp_path / "config")

    refused(repo, folder, "cannot read")


@pytest.mark.parametrize("section", ["include", 'includeIf "gitdir:/"'])
def test_more_config_that_holds_the_entries_is_refused(repo, folder, tmp_path, section):
    lfs_in_project(repo)
    (tmp_path / "more").write_text("".join(f'[filter "lfs"]\n\t{key} = {value}\n' for key, value in gitsafe.LFS_ENTRIES))
    with (folder / ".git" / "config").open("a") as config:
        config.write(f"[{section}]\n\tpath = {tmp_path / 'more'}\n")

    refused(repo, folder, "git config points to more config")


@pytest.mark.parametrize("more", ["a file", "a pipe"])
def test_more_config_beside_the_entries_is_refused(repo, folder, tmp_path, monkeypatch, more):
    monkeypatch.setattr(gitsafe, "FOLDER_CONFIG_TIMEOUT", 5)
    lfs_in_project(repo)
    lfs_in_folder(folder)
    if more == "a pipe":
        os.mkfifo(tmp_path / "more")
    else:
        (tmp_path / "more").write_text('[filter "lfs"]\n\trequired = false\n')
    run_git(folder, "config", "include.path", str(tmp_path / "more"))

    refused(repo, folder, "git config points to more config")


def test_a_worktree_config_of_the_folder_is_refused(repo, folder):
    lfs_in_project(repo)
    lfs_in_folder(folder)
    run_git(folder, "config", "extensions.worktreeConfig", "true")
    run_git(folder, "config", "--worktree", "filter.lfs.required", "false")

    refused(repo, folder, "git config points to more config")


def test_a_config_read_that_takes_too_long_is_refused(repo, folder, monkeypatch):
    lfs_in_project(repo)
    lfs_in_folder(folder)
    monkeypatch.setattr(gitsafe, "FOLDER_CONFIG_TIMEOUT", 0)

    refused(repo, folder, "takes too long")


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


@pytest.mark.parametrize("a_folder", [False, True])
def test_a_link_whose_target_names_a_filter_is_refused(repo, folder, a_folder):
    if a_folder:  # the folder walk then lists the link among the folders
        (folder / "* filter=fake").mkdir()
    (folder / ".gitattributes").symlink_to("* filter=fake")

    refused(repo, folder, "`fake`, named in `.gitattributes` in the task folder")


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
def test_the_take_over_limits_hold_for_the_filter_check(repo, folder, conn, tmp_path):
    was = run_git(repo, "rev-parse", "task/T-1")
    (folder / ".gitattributes").write_text("#\n" * 10_000)  # over the cap, and too large for the git-lfs check to read
    run_git(folder, "add", ".gitattributes")
    run_git(folder, "-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-q", "-m", "attributes")
    project = {"id": "toy", "repo_path": str(repo), "main_branch": "main"}

    with pytest.raises(takeover.TakeoverRefused) as e:
        takeover.take_over(conn, None, project, "T-1", folder, data_dir=tmp_path / "data", max_output=10_000)

    assert e.value.category == "import_failed"
    assert run_git(repo, "rev-parse", "task/T-1") == was


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
@pytest.mark.parametrize("layout", ["own folder", "worktree"])
def test_a_task_sent_back_in_a_project_with_a_refused_config_waits_in_the_queue(manual, layout):  # noqa: F811
    if layout == "own folder":
        t = Task(manual)
        flow, tid = t.flow, t.id
    else:
        manual.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
        flow, tid = manual.c.app.state.flow, manual.plan_and_approve_specs()[0]
        manual.until(lambda: manual.task(tid)["status"] == "ready", "ready")
        manual.ok(manual.post(f"/tasks/{tid}/assign"), 201)
        manual.wait_task(tid, "review")
    run_git(manual.repo, "config", "filter.fake.clean", "cat")

    assert manual.c.portal.call(flow._send_back, "demo", tid, "fix it") == "builder_queued"

    assert [r["kind"] for r in manual.sql("SELECT kind FROM start_queue")] == ["builder_restart"]


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
@pytest.mark.parametrize("where", ["a link target", "a folder name"])
@pytest.mark.parametrize("layout", ["own folder", "worktree"])
def test_a_name_that_is_not_utf_8_is_refused_and_the_restart_waits(manual, layout, where):  # noqa: F811
    if layout == "own folder":
        t = Task(manual)
        flow, tid, folder = t.flow, t.id, t.folder
    else:
        manual.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
        flow, tid = manual.c.app.state.flow, manual.plan_and_approve_specs()[0]
        manual.until(lambda: manual.task(tid)["status"] == "ready", "ready")
        manual.ok(manual.post(f"/tasks/{tid}/assign"), 201)
        manual.wait_task(tid, "review")
        folder = manual.repo / ".worktrees" / tid
    odd = os.fsdecode(b"\xff")
    if where == "a link target":
        (folder / ".gitattributes").symlink_to(f"* filter=fake{odd}")
    else:
        (folder / f"a{odd}").mkdir()
        (folder / f"a{odd}" / ".gitattributes").write_text(FAKE)
    if layout == "worktree":  # git reads the staged link
        run_git(folder, "add", "-A")

    assert manual.c.portal.call(flow._send_back, "demo", tid, "fix it") == "builder_queued"

    [row] = manual.sql("SELECT kind, last_error FROM start_queue")
    assert row["kind"] == "builder_restart" and "`fake" in row["last_error"]


@pytest.mark.parametrize("odd", ["too large", "a pipe", "a folder that cannot be listed", "a linked git dir info",
                                 "a link in place of the folder"])
def test_what_cannot_be_read_is_refused(repo, folder, tmp_path, monkeypatch, odd):
    if odd == "too large":
        (folder / ".gitattributes").write_text("#" * 1_000_001)
    elif odd == "a pipe":
        os.mkfifo(folder / ".gitattributes")
    elif odd == "a folder that cannot be listed":
        (folder / "closed").mkdir()
        scandir = os.scandir

        def closed(path):  # injected, not by permissions: root lists every folder
            if str(path) == str(folder / "closed"):
                raise PermissionError(13, "Permission denied", str(path))
            return scandir(path)

        monkeypatch.setattr(os, "scandir", closed)
    elif odd == "a linked git dir info":
        (tmp_path / "info").mkdir()
        (folder / ".git" / "info").rename(tmp_path / "was")
        (folder / ".git" / "info").symlink_to(tmp_path / "info")
    else:
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path / "moved")

    refused(repo, folder, "cannot read")


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
@pytest.mark.parametrize("text, linked", [(FAKE, False), (LFS, False), (FAKE, True)])
def test_a_commit_of_what_only_the_index_held_is_not_taken_over(repo, folder, conn, tmp_path, text, linked):
    was = run_git(repo, "rev-parse", "task/T-1")
    if linked:  # git takes the target of a staged link as the text
        (folder / ".gitattributes").symlink_to(text.strip())
    else:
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
