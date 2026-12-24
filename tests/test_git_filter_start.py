"""A project whose attributes files name a git filter that agents cannot run does not start. The filter here is a fake
program that only the user's own git config names."""

import pytest

from moshpit import gitsafe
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


def state(env):
    return (run_git(env.repo, "rev-parse", "HEAD"), run_git(env.repo, "branch", "--list", "task/*"),
            env.q("SELECT status, worktree_path FROM task"), env.q("SELECT id FROM run"))


@pytest.mark.parametrize("name,text,shown", [
    (".gitattributes", "*.cfg filter=fake\n", "`.gitattributes` on `main`"),
    ("deep/er/.gitattributes", "# keys\r\n*.cfg -text\tfilter=fake\r\n", "`deep/er/.gitattributes` on `main`"),
    (".gitattributes", '"my keys/*" filter=fake\n', "`.gitattributes` on `main`"),
    (".gitattributes", "[attr]kept filter=fake\n*.cfg kept\n", "`.gitattributes` on `main`"),
    (".gitattributes", "*.big filter=lfs\n*.cfg filter=nowhere\n", "`.gitattributes` on `main`"),
    (".git/info/attributes", "*.cfg filter=fake\n", "`.git/info/attributes`")])
def test_no_run_starts_and_nothing_is_committed(env, name, text, shown):
    tid = env.task()
    if name.startswith(".git/"):
        (env.repo / name).parent.mkdir(exist_ok=True)
        (env.repo / name).write_text(text)
    else:
        put(env.repo, name, text)
    before = state(env)

    with pytest.raises(RunError) as refused:
        run(env.mgr.start_run("demo", "A-05", tid))

    filter_name = "nowhere" if "nowhere" in text else "fake"
    assert refused.value.code == "GIT_FILTER_REFUSED"
    assert "does not start in a project with a git filter it cannot run" in refused.value.message
    assert f"`{filter_name}`, named in {shown}" in refused.value.message
    assert f"`filter={filter_name}`" in refused.value.message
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


def test_the_advice_for_a_filter_in_the_repo_config_says_that_agents_cannot_run_yours(env):
    run_git(env.repo, "config", "filter.x.clean", "cat")

    with pytest.raises(GateError, match="Agents cannot run a filter from your own config"):
        gitsafe.check_filters(env.repo, "main")
