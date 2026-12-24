"""A project whose attributes files name a git filter that agents cannot run does not start. The filter here is a fake
program that only the user's own git config names."""

import pytest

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
    e.marker = marker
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
    None, "*.big filter=lfs diff=lfs merge=lfs -text\n", "# *.cfg filter=fake\n*.cfg -filter\n*.x !filter\nfilter=fake\n"])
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
