"""A project whose attributes files name a git filter that agents cannot run does not start. The filter here is a fake
program that only the user's own git config names."""

import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe
from moshpit.api import project_detail
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.conftest import run_git
from tests.run_env import Env
from tests.test_runs import finish_behavior, run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    marker = tmp_path / "filter-ran"
    program = tmp_path / "fake-filter"
    program.write_text(f"#!/bin/sh\necho ran >> '{marker}'\ncat\n")
    program.chmod(0o755)
    config = tmp_path / "user.gitconfig"
    config.write_text(f'[filter "fake"]\n\tclean = {program}\n\tsmudge = {program}\n\trequired = true\n')
    e = Env(tmp_path, repo, monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    e.marker, e.config = marker, config
    e.sdk.behavior = finish_behavior()
    yield e
    e.close()


def put(repo, name, text):
    """Commit the file `name` to main."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    run_git(repo, "add", name)
    run_git(repo, "commit", "-q", "-m", "attributes")


def set_up_lfs(repo, **entries):
    """What `git lfs install --local` writes to the project's config."""
    for key, value in {"clean": "git-lfs clean -- %f", "smudge": "git-lfs smudge -- %f",
                       "process": "git-lfs filter-process", "required": "true", **entries}.items():
        if value is not None:
            run_git(repo, "config", f"filter.lfs.{key}", value)


def state(env):
    return (run_git(env.repo, "rev-parse", "HEAD"), run_git(env.repo, "branch", "--list", "task/*"),
            env.q("SELECT status, worktree_path FROM task"), env.q("SELECT id FROM run"))


@pytest.mark.parametrize("name,text,shown", [
    (".gitattributes", "*.cfg filter=fake\n", "`.gitattributes` on `main`"),
    ("deep/er/.gitattributes", "# keys\r\n*.cfg -text\tfilter=fake\r\n", "`deep/er/.gitattributes` on `main`"),
    (".gitattributes", '"my keys/*" filter=fake\n', "`.gitattributes` on `main`"),
    (".gitattributes", "[attr]kept filter=fake\n*.cfg kept\n", "`.gitattributes` on `main`"),
    (".gitattributes", "*.big filter=lfs\n*.cfg filter=nowhere\n", "`.gitattributes` on `main`"),
    (".gitattributes", '"*.cfg"filter=fake\n', "`.gitattributes` on `main`"),
    (".git/info/attributes", "*.cfg filter=fake\n", "`.git/info/attributes`")])
def test_no_run_starts_and_nothing_is_committed(env, name, text, shown):
    tid = env.task()
    if name.startswith(".git/"):
        (env.repo / name).parent.mkdir(exist_ok=True)
        (env.repo / name).write_text(text)
    else:
        put(env.repo, name, text)
    if "filter=lfs" in text:
        set_up_lfs(env.repo)
    before = state(env)

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_run("demo", "A-05", tid))

    filter_name = "nowhere" if "nowhere" in text else "fake"
    assert refused.value.code == "GIT_FILTER_REFUSED"
    assert "does not start in a project with a git filter it cannot run" in refused.value.message
    assert f"`{filter_name}`, named in {shown}" in refused.value.message
    assert (f"Only if the filter does not protect secrets: take `filter={filter_name}` out of that file, then remove "
            "its entry from the project's own git config, if there is one. Leave your user git config as it is."
            ) in refused.value.message
    assert state(env) == before and not env.marker.exists()


def test_the_lead_does_not_start_either(env):
    put(env.repo, ".gitattributes", "*.cfg filter=fake\n")

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_lead("demo"))

    assert refused.value.code == "GIT_FILTER_REFUSED" and env.q("SELECT id FROM run") == []


@pytest.mark.parametrize("text", [
    None, "*.big filter=lfs diff=lfs merge=lfs -text\n", "# *.cfg filter=fake\n*.cfg -filter\n*.x !filter\nfilter=fake\n",
    "\ufeff# *.cfg filter=fake\n  # x filter=fake\n*.x filter=\n\"a filter=fake\" text\n"])
def test_a_project_with_git_lfs_or_no_filter_starts(env, text):
    tid = env.task()
    if text and "filter=lfs" in text:
        set_up_lfs(env.repo)
    if text:
        put(env.repo, ".gitattributes", text)

    async def go():
        started = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(started["id"])["status"] != "running")
        return started

    assert env.run(run(go())["id"])["status"] == "finished"
    assert env.q("SELECT worktree_path FROM task")[0]["worktree_path"]


def test_a_link_in_the_tree_is_not_read_as_git_does_not_read_it(env):
    (env.repo / ".gitattributes").symlink_to("x filter=fake")
    run_git(env.repo, "add", ".gitattributes")
    run_git(env.repo, "commit", "-q", "-m", "link")

    gitsafe.check_filters(env.repo, "main")


def test_a_linked_info_file_is_read_as_git_reads_it(env, tmp_path):
    (tmp_path / "shared").write_bytes(b"\xef\xbb\xbf*.cfg filter=fake\n# \xff\n")
    (env.repo / ".git" / "info").mkdir(exist_ok=True)
    (env.repo / ".git" / "info" / "attributes").symlink_to(tmp_path / "shared")

    with pytest.raises(GateError, match="`fake`, named in `.git/info/attributes`"):
        gitsafe.check_filters(env.repo, "main")


@pytest.mark.parametrize("broken", ["info is a folder", "info is too big", "a blob is lost"])
def test_attributes_that_cannot_be_read_stop_the_start(env, broken):
    info = env.repo / ".git" / "info" / "attributes"
    info.parent.mkdir(exist_ok=True)
    if broken == "info is a folder":
        info.mkdir()
    elif broken == "info is too big":
        info.write_text("#" * 1_000_001)
    else:
        put(env.repo, ".gitattributes", "*.cfg text\n")
        blob = run_git(env.repo, "rev-parse", "HEAD:.gitattributes").strip()
        (env.repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_lead("demo"))

    assert refused.value.code == "GIT_FILTER_REFUSED" and "it cannot read" in refused.value.message


def test_a_repo_without_the_main_branch_has_no_filter_to_refuse(tmp_path):
    run_git(tmp_path, "init", "-q", "-b", "main")

    gitsafe.check_filters(tmp_path, "main")


def test_a_filter_added_while_a_run_waits_in_the_queue_stops_it(env, monkeypatch):
    tid = env.task()
    can_start = env.mgr._can_start
    monkeypatch.setattr(env.mgr, "_can_start", lambda entry: False)

    async def go():
        queued = await env.mgr.start_run("demo", "A-05", tid)
        put(env.repo, ".gitattributes", "*.cfg filter=fake\n")
        monkeypatch.setattr(env.mgr, "_can_start", can_start)
        await env.mgr._drain()
        return queued

    queued = run(go())

    assert env.run(queued["id"])["exit_reason"] == "start" and not env.marker.exists()
    assert "git filter it cannot run" in env.agent("A-05")["step"]


@pytest.mark.parametrize("entries", [
    None, {"required": None}, {"required": "false"}, {"clean": None, "process": None}],
    ids=["only in your config", "not required", "required is off", "no program"])
def test_git_lfs_the_project_does_not_set_up_itself_is_refused(env, entries, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # a global `git lfs install`
    (tmp_path / ".gitconfig").write_text('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\trequired = true\n')
    if entries is not None:
        set_up_lfs(env.repo, **entries)
    put(env.repo, ".gitattributes", "*.big filter=lfs\n")

    with pytest.raises(GateError) as refused:
        gitsafe.check_filters(env.repo, "main")

    assert "`lfs`, named in `.gitattributes` on `main`" in refused.value.message
    assert "Run `git lfs install --local` in the project." in refused.value.message


@pytest.mark.parametrize("entries", [{"process": None}, {"clean": None, "required": "yes"}])
def test_git_lfs_with_one_program_entry_and_required_is_enough(env, entries):
    set_up_lfs(env.repo, **entries)
    put(env.repo, ".gitattributes", "*.big filter=lfs\n")

    gitsafe.check_filters(env.repo, "main")


@pytest.mark.parametrize("how", ["named by the config", "relative", "XDG", "home"])
def test_a_filter_in_your_own_attributes_file_is_refused(env, tmp_path, monkeypatch, how):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    file = tmp_path / "mine"
    if how == "relative":
        file = env.repo / "mine"
    elif how == "XDG":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        file = tmp_path / "xdg" / "git" / "attributes"
    elif how == "home":
        file = tmp_path / "home" / ".config" / "git" / "attributes"
    if how in ("named by the config", "relative"):
        (tmp_path / "home").mkdir()
        (tmp_path / "home" / ".gitconfig").write_text(
            f"[core]\n\tattributesFile = {'mine' if how == 'relative' else file}\n")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("*.cfg filter=fake\n")

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_lead("demo"))

    assert "`fake`, named in `" in refused.value.message
    assert f"{file.name}` (your own attributes file)" in refused.value.message and not env.marker.exists()
    assert "does not protect secrets in any of your projects: take" in refused.value.message


@pytest.mark.parametrize("value", ["/dev/null", "", "/nowhere/at/all"])
def test_no_attributes_file_of_your_own_refuses_nothing(env, value):
    run_git(env.repo, "config", "core.attributesFile", value)

    gitsafe.check_filters(env.repo, "main")


def test_an_own_attributes_setting_git_cannot_read_stops_the_start(env):
    run_git(env.repo, "config", "core.attributesFile", "~no-such-user-here/x")

    with pytest.raises(GateError, match="it cannot read"):
        gitsafe.check_filters(env.repo, "main")


def test_an_attributes_file_named_by_the_projects_config_is_read(env):
    (env.repo / "mine").write_text("*.cfg filter=fake\n")
    run_git(env.repo, "config", "core.attributesFile", "mine")

    with pytest.raises(GateError, match="`fake`, named in `.*mine` \\(the file `core.attributesFile` names\\)"):
        gitsafe.check_filters(env.repo, "main")


def test_the_system_attributes_file_is_read(env, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "_system_attributes", lambda repo, env: tmp_path / "gitattributes")
    (tmp_path / "gitattributes").write_text("*.cfg filter=fake\n")

    with pytest.raises(GateError, match="`fake`, named in `.*/gitattributes`"):
        gitsafe.check_filters(env.repo, "main")


def test_attr_tree_in_the_projects_config_is_refused(env):
    run_git(env.repo, "config", "attr.tree", "HEAD")

    with pytest.raises(GateError, match="Remove `attr.tree` from the project's git config"):
        gitsafe.check_filters(env.repo, "main")


def test_attr_tree_in_your_own_config_refuses_nothing(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".gitconfig").write_text("[attr]\n\ttree = HEAD\n")

    gitsafe.check_filters(env.repo, "main")


def test_an_empty_filter_name_is_refused_when_a_filter_has_it(env):
    put(env.repo, ".gitattributes", "*.cfg filter=\n")
    gitsafe.check_filters(env.repo, "main")
    with env.config.open("a") as config:
        config.write('[filter ""]\n\tclean = cat\n')
    run_git(env.repo, "config", "filter..required", "true")

    with pytest.raises(GateError, match="``, named in `.gitattributes`"):
        gitsafe.check_filters(env.repo, "main")


def test_an_empty_filter_name_that_only_your_config_has_is_refused(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".gitconfig").write_text(f'[filter ""]\n\tclean = {tmp_path / "fake-filter"}\n\trequired = true\n')
    put(env.repo, ".gitattributes", "*.cfg filter=\n")

    with pytest.raises(GateError, match="``, named in `.gitattributes`"):
        gitsafe.check_filters(env.repo, "main")

    assert not env.marker.exists()


def test_a_main_branch_git_cannot_read_stops_the_start(env):
    (env.repo / ".git" / "refs" / "heads" / "main").write_text("broken\n")

    with pytest.raises(GateError, match="it cannot read"):
        gitsafe.check_filters(env.repo, "main")


def finished_task(env):
    """A task whose first run is over: it has its branch and folder. Ready for the next run."""
    tid = env.task()

    async def go():
        started = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(started["id"])["status"] != "running")

    run(go())
    env.conn.execute("UPDATE task SET status = 'building' WHERE id = ?", (tid,))
    env.conn.commit()
    return tid, Path(env.q("SELECT worktree_path FROM task")[0]["worktree_path"])


@pytest.mark.parametrize("where,shown", [
    ("committed", "`sub/.gitattributes` on `task/{tid}`"), ("uncommitted", "`sub/.gitattributes` in the task folder"),
    ("ignored", "`sub/.gitattributes` in the task folder"), ("main", "`sub/.gitattributes` on `main`")])
@pytest.mark.parametrize("resume", [False, True], ids=["start", "launch"])
def test_the_next_run_of_a_task_is_refused_and_keeps_the_folder(env, monkeypatch, where, shown, resume):
    tid, folder = finished_task(env)
    top = env.repo if where == "main" else folder
    if where in ("main", "committed"):
        put(top, "sub/.gitattributes", "*.cfg filter=fake\n")
    else:
        (folder / "sub").mkdir()
        (folder / "sub" / ".gitattributes").write_text("*.cfg filter=fake\n")
        if where == "ignored":
            (env.repo / ".git" / "info").mkdir(exist_ok=True)
            (env.repo / ".git" / "info" / "exclude").write_text("sub/\n")
    if resume:  # past the check of start_run: the one every launch and resume goes through
        calls = []
        real = env.mgr._refuse_filters
        monkeypatch.setattr(env.mgr, "_refuse_filters", lambda p, t: calls.append(1) if not calls else real(p, t))

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_run("demo", "A-05", tid))

    assert f"`fake`, named in {shown.format(tid=tid)}." in refused.value.message
    assert folder.is_dir() and run_git(env.repo, "branch", "--list", f"task/{tid}")
    assert env.q("SELECT status FROM task") == [{"status": "building"}] and not env.marker.exists()


def test_links_and_repositories_inside_the_task_folder_are_not_read(env):
    _, folder = finished_task(env)
    (folder / "linked").mkdir()
    (folder / "linked" / ".gitattributes").symlink_to(env.repo / "elsewhere")
    (env.repo / "elsewhere").write_text("*.cfg filter=fake\n")
    run_git(folder, "init", "-q", "inner")
    (folder / "inner" / ".gitattributes").write_text("*.cfg filter=fake\n")

    gitsafe.check_filters(env.repo, "main", None, folder)


def test_the_project_page_says_that_moshpit_does_not_push_git_lfs(env):
    assert project_detail(env.conn, "demo", None)["lfs_note"] is None
    set_up_lfs(env.repo)

    assert "moshpit does not push such a project" in project_detail(env.conn, "demo", None)["lfs_note"]
    run_git(env.repo, "config", "--remove-section", "filter.lfs")
    (env.repo / ".git/info/attributes").write_text("*.bin filter=lfs\n")  # named is enough: the push is refused too
    assert "moshpit does not push such a project" in project_detail(env.conn, "demo", None)["lfs_note"]
    (env.repo / ".git/config").write_text("[broken\n")  # it cannot be told: the page loads, without the note
    assert project_detail(env.conn, "demo", None)["lfs_note"] is None


def test_a_config_entry_moshpit_does_not_run_with_stops_the_check_itself(env):
    run_git(env.repo, "config", "includeIf.onbranch:x.path", "other")
    with pytest.raises(GateError, match="conditional include"):
        gitsafe.check_filters(env.repo, "main")


def test_a_config_git_cannot_read_is_not_taken_as_no_git_lfs(env):
    (env.repo / ".git/config").write_text("[broken\n")
    with pytest.raises(ValueError, match="git config cannot be read"):
        gitsafe.lfs_set_up(env.repo)


def test_the_system_attributes_file_is_the_one_git_names(env, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "SYSTEM_ATTRIBUTES", tmp_path / "not-this")
    said = run_git(env.repo, "var", "GIT_ATTR_SYSTEM").strip()

    assert gitsafe._system_attributes(env.repo, gitsafe.host_env(env.repo)) == Path(said)


@pytest.mark.parametrize("dot_git", ["folder", "file", "folder with only HEAD", "file that points nowhere"])
def test_an_entry_named_git_that_is_no_repository_hides_nothing(env, dot_git):
    _, folder = finished_task(env)
    (folder / "sub").mkdir()
    if dot_git.startswith("folder"):
        (folder / "sub" / ".git").mkdir()
        if dot_git == "folder with only HEAD":
            (folder / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    else:
        (folder / "sub" / ".git").write_text("gitdir: /nowhere\n" if "nowhere" in dot_git else "")
    (folder / "sub" / ".gitattributes").write_text("*.cfg filter=fake\n")

    with pytest.raises(GateError, match="`sub/.gitattributes` in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_a_staged_attributes_file_that_left_the_folder_is_read(env):
    _, folder = finished_task(env)
    (folder / ".gitattributes").write_text("*.cfg filter=fake\n")
    run_git(folder, "add", ".gitattributes")
    (folder / ".gitattributes").unlink()

    with pytest.raises(GateError, match="`.gitattributes` staged in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


@pytest.mark.parametrize("where", ["an included file", "the worktree's config"])
def test_git_lfs_that_is_not_required_in_the_end_is_refused(env, tmp_path, where):
    _, folder = finished_task(env)
    set_up_lfs(env.repo)
    put(env.repo, ".gitattributes", "*.big filter=lfs\n")
    gitsafe.check_filters(env.repo, "main", None, folder)
    if where == "an included file":
        (tmp_path / "off").write_text('[filter "lfs"]\n\trequired = false\n')
        run_git(env.repo, "config", "include.path", str(tmp_path / "off"))
    else:
        run_git(env.repo, "config", "extensions.worktreeConfig", "true")
        run_git(folder, "config", "--worktree", "filter.lfs.required", "false")

    with pytest.raises(GateError, match="does not set up git-lfs"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_a_task_folder_that_is_gone_leaves_the_branches_checked(env, tmp_path):
    gitsafe.check_filters(env.repo, "main", None, tmp_path / "gone")
    put(env.repo, ".gitattributes", "*.cfg filter=fake\n")

    with pytest.raises(GateError, match="`fake`, named in `.gitattributes` on `main`"):
        gitsafe.check_filters(env.repo, "main", None, tmp_path / "gone")


def dependency(folder, ignore, text="*.bin filter=lfs\n"):
    """A package under node_modules of the task folder that ships an attributes file."""
    (folder / "node_modules" / "dep").mkdir(parents=True)
    (folder / "node_modules" / "dep" / ".gitattributes").write_text(text)
    (folder / ".gitignore").write_text(ignore)


def test_git_lfs_named_in_an_ignored_dependency_stops_no_task(env):
    _, folder = finished_task(env)
    dependency(folder, "node_modules/\n")

    gitsafe.check_filters(env.repo, "main", None, folder)


@pytest.mark.parametrize("how", ["not ignored", "ignored only by your own exclude file", "holds a tracked file",
                                 "another filter"])
def test_a_dependency_git_could_apply_it_from_is_refused(env, tmp_path, monkeypatch, how):
    monkeypatch.setenv("HOME", str(tmp_path))
    _, folder = finished_task(env)
    dependency(folder, "node_modules/\n" if how in ("holds a tracked file", "another filter") else "",
               "*.bin filter=fake\n" if how == "another filter" else "*.bin filter=lfs\n")
    if how == "ignored only by your own exclude file":
        (tmp_path / "mine").write_text("node_modules/\n")
        (tmp_path / ".gitconfig").write_text(f"[core]\n\texcludesFile = {tmp_path / 'mine'}\n")
    if how == "holds a tracked file":
        (folder / "node_modules" / "dep" / "kept.bin").write_text("x")
        run_git(folder, "add", "-f", "node_modules/dep/kept.bin")

    with pytest.raises(GateError, match="`node_modules/dep/.gitattributes` in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_a_staged_link_that_left_the_folder_is_read_as_git_reads_it(env):
    _, folder = finished_task(env)
    (folder / ".gitattributes").symlink_to("*.cfg filter=fake")
    run_git(folder, "add", ".gitattributes")
    (folder / ".gitattributes").unlink()

    with pytest.raises(GateError, match="`.gitattributes` staged in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_the_file_in_the_folder_counts_and_not_its_staged_copy(env):
    _, folder = finished_task(env)
    (folder / ".gitattributes").write_text("*.cfg filter=fake\n")
    run_git(folder, "add", ".gitattributes")
    (folder / ".gitattributes").write_text("*.cfg text\n")

    gitsafe.check_filters(env.repo, "main", None, folder)


@pytest.mark.parametrize("broken", ["the index", "a staged blob"])
def test_a_staged_file_that_cannot_be_read_is_refused(env, broken):
    _, folder = finished_task(env)
    (folder / ".gitattributes").write_text("*.cfg text eol=lf\n")
    run_git(folder, "add", ".gitattributes")
    (folder / ".gitattributes").unlink()
    if broken == "the index":
        Path(run_git(folder, "rev-parse", "--path-format=absolute", "--git-path", "index").strip()).write_text("x")
    else:
        blob = run_git(folder, "rev-parse", ":.gitattributes").strip()
        (env.repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    with pytest.raises(GateError, match="cannot read"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_an_ignore_check_that_fails_is_refused(env, monkeypatch):
    _, folder = finished_task(env)
    dependency(folder, "node_modules/\n")
    read = gitsafe._read
    monkeypatch.setattr(gitsafe, "_read", lambda repo, e, *args: (
        subprocess.CompletedProcess(args, 128, b"", b"") if "check-ignore" in args else read(repo, e, *args)))

    with pytest.raises(GateError, match="cannot read"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_your_own_config_does_not_decide_what_is_ignored(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".gitconfig").write_text("[core]\n\tignoreCase = true\n")
    _, folder = finished_task(env)
    dependency(folder, "NODE_MODULES/\n")

    with pytest.raises(GateError, match="`node_modules/dep/.gitattributes` in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_git_lfs_at_the_top_of_the_task_folder_is_never_passed_over(env):
    _, folder = finished_task(env)
    run_git(folder, "rm", "-r", "-q", "--cached", ".")  # git calls a top folder with nothing tracked ignored
    (folder / ".gitignore").write_text("*\n!*.big\n")
    (folder / ".gitattributes").write_text("*.big filter=lfs\n")

    with pytest.raises(GateError, match="`.gitattributes` in the task folder"):
        gitsafe.check_filters(env.repo, "main", None, folder)


def test_an_ignored_folder_is_asked_about_once_for_each_file(env, monkeypatch):
    _, folder = finished_task(env)
    dependency(folder, "node_modules/\n", "*.bin filter=lfs\n" * 3)
    read, asked = gitsafe._read, []
    monkeypatch.setattr(gitsafe, "_read", lambda repo, e, *args: asked.append(args) or read(repo, e, *args))

    gitsafe.check_filters(env.repo, "main", None, folder)

    assert sum("check-ignore" in args for args in asked) == 1
    assert not any("--resolve-git-dir" in args for args in asked)  # no folder here holds a `.git`


def test_the_users_own_git_lfs_setup_is_not_the_projects(env, user_config):
    for key, value in gitsafe.LFS_ENTRIES:
        run_git(env.repo, "config", "--global", f"filter.lfs.{key}", value)

    assert not gitsafe.lfs_set_up(env.repo)
    assert not gitsafe.uses_lfs(env.repo, "main")
    assert project_detail(env.conn, "demo", None)["lfs_note"] is None
