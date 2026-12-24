"""`sandbox.read_paths` in the user config: folders and files that the operator opens to agent Bash."""

import asyncio
import os
import sys
from pathlib import Path

import pytest
import yaml

from moshpit import userconfig
from moshpit.runs.manager import RunError
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable
from tests.fakes import FakeSDK
from tests.run_env import Env
from tests.conftest import init_repo
from tests.test_agent_bash_reads import PLANTED, place  # noqa: F401
from tests.test_runs import hang_behavior, run


def config(value, path: Path | None = None) -> None:
    path = path or userconfig.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"sandbox": {"read_paths": value}}))


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.sdk.behavior = hang_behavior()
    yield e
    e.close()


def readable(env) -> list[str]:
    """The read list of a run that starts now."""
    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.sdk.clients)
        await env.mgr.kill_all()
        await env.until(lambda: not env.mgr.live)
    run(go())
    return env.client().options.sandbox["filesystem"]["allowRead"]


def test_bash_runs_a_tool_from_an_opened_folder_and_a_denied_file_in_it_stays_closed(place, monkeypatch):  # noqa: F811
    tool, denied, beside = place.plant("home/tools/bin/hello", "home/tools/secret/key", "home/other/file")
    tool.write_text("#!/bin/sh\necho tool-ran\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    said = place.run("hello", f"cat '{denied}' '{beside}' 2>&1; true",
                     read_paths=(str(place.home / "tools"),), deny_read=(str(denied.parent),))
    assert "tool-ran" in said and PLANTED not in said


@pytest.mark.parametrize("entry", ["home", ".", "/", "home/.ssh", "home/.ssh/sub", "link-to-home", "home/proj",
                                   "home/proj/.worktrees/T-2", "home/code", "home/proj/link", "link", "through/sub",
                                   "data-scratch", "data-scratch/run-2", "data-uv-cache", "data-uv-cache/task-2"])
def test_no_run_starts_with_an_entry_that_opens_home_a_secret_or_the_project(place, entry):  # noqa: F811
    (place.home / ".ssh" / "sub").mkdir(parents=True)
    (place.top / "link-to-home").symlink_to(place.home)
    place.plant("tools/sub/file", "data-scratch/run-2/file", "data-uv-cache/task-2/file")
    for link in ("home/proj/link", "link", "through"):  # whoever can change a link chooses what it opens
        (place.top / link).symlink_to(place.top / "tools")
    repo = place.repo
    if entry == "home/code":  # a folder that holds the project
        repo = place.home / "code" / "proj"
        repo.mkdir(parents=True)
    sdk = FakeSDK()
    spec = place.spec(repo=str(repo), deny_read=(str(place.home / ".ssh"),), read_paths=(str(place.top / entry),))
    with pytest.raises(SandboxUnavailable, match="sandbox.read_paths") as refused:
        asyncio.run(ClaudeAdapter(sdk).start(spec))
    assert str(place.top) not in str(refused.value) and not sdk.clients


def test_a_run_gets_the_entries_of_the_user_config(env, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "one-file").write_text("x")
    config([str((tmp_path / n).resolve()) for n in ("real", "one-file")])
    assert {str((tmp_path / n).resolve()) for n in ("real", "one-file")} <= set(readable(env))


def test_a_repo_inside_a_closed_folder_can_still_be_used(place):  # noqa: F811
    [beside] = place.plant("home/beside")
    said = place.run("cat README.md && git log --oneline | wc -l && touch made", f"cat '{beside}'",
                     closed_roots=(str(place.top),))
    assert "hello" in said and PLANTED not in said and (place.wt / "made").exists()


def test_the_data_folder_stays_closed_when_the_repo_is_inside_it(env):
    data = Path(env.mgr.data_dir).resolve()
    repo = data / "repo"
    data.mkdir(exist_ok=True)
    init_repo(repo)
    (data / "private").write_text(PLANTED)
    env.conn.execute("UPDATE project SET repo_path = ? WHERE id = 'demo'", (str(repo),))
    env.conn.commit()
    config([str(data / "private")])

    async def go():
        r = await env.mgr.start_lead("demo")
        await env.until(lambda: env.run(r["id"])["status"] != "running" or env.sdk.clients)
        assert env.run(r["id"])["status"] == "failed" and not env.sdk.clients
    run(go())


@pytest.mark.parametrize("name", ["t*ls", "t?ls", "t[o]ls", "t{o,x}ls"])
def test_an_entry_with_pattern_characters_stops_the_start(tmp_path, name):  # it would open its neighbours too
    (tmp_path / name).mkdir()
    config([str(tmp_path / name)])
    with pytest.raises(userconfig.ConfigError, match="entry 1 must be"):
        userconfig.sandbox_read_paths()


@pytest.mark.parametrize("text", [None, "", "fs: {}", "sandbox:", "sandbox: {}", "sandbox: {read_paths: []}"])
def test_nothing_is_opened_without_entries(text):
    userconfig.path().unlink()
    if text is not None:
        userconfig.path().write_text(text)
    assert userconfig.sandbox_read_paths() == []


@pytest.mark.parametrize("value", ["/usr", None, ["relative"], ["."], ["~/tools"], [1], ["/not/there"], ["/a\0b"]])
def test_a_wrong_value_stops_the_start_and_names_the_key(env, value):
    config(value)

    async def go():
        with pytest.raises(RunError, match="sandbox.read_paths in config.yaml is invalid") as refused:
            await env.mgr.start_run("demo", "A-05", env.task())
        assert refused.value.code == "READ_PATHS"
    run(go())
    assert not env.sdk.clients


@pytest.mark.parametrize("text", ["sandbox: [", "- a list", "sandbox: text", "sandbox: " + "[" * 3000])
def test_a_config_that_cannot_be_read_as_one_stops_the_start(env, text):
    userconfig.path().parent.mkdir(parents=True, exist_ok=True)
    userconfig.path().write_text(text)

    async def go():
        with pytest.raises(RunError, match="sandbox.read_paths in config.yaml is invalid"):
            await env.mgr.start_run("demo", "A-05", env.task())
    run(go())


@pytest.mark.parametrize("place_of", ["file in a repo", "link to a repo", "link in a repo", "linked folder in a repo",
                                      "link through a repo", "link with dots", "run folder", "task cache"])
def test_a_config_that_an_agent_could_change_opens_nothing(env, tmp_path, monkeypatch, place_of):
    other, safe, data = tmp_path / "other-repo", tmp_path / "safe", Path(env.mgr.data_dir)
    env.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES"
                     " ('other', 'u-other', 'Other', ?, '2026-01-01')", (str(other),))
    env.conn.commit()
    (tmp_path / "tools").mkdir()
    for folder in (other, safe):
        config([str((tmp_path / "tools").resolve())], folder / "config.yaml")
    (tmp_path / "to-repo.yaml").symlink_to(other / "config.yaml")
    (other / "link.yaml").symlink_to(safe / "config.yaml")
    (other / "folder").symlink_to(safe)
    (tmp_path / "through.yaml").symlink_to("other-repo/folder/config.yaml")
    (tmp_path / "dots.yaml").symlink_to("safe/../other-repo/link.yaml")
    file = {"file in a repo": other / "config.yaml", "link to a repo": tmp_path / "to-repo.yaml",
            "link in a repo": other / "link.yaml", "linked folder in a repo": other / "folder" / "config.yaml",
            "link through a repo": tmp_path / "through.yaml", "link with dots": tmp_path / "dots.yaml",
            "run folder": data.parent / f"{data.name}-scratch" / "run-x" / "config.yaml",
            "task cache": data.parent / f"{data.name}-uv-cache" / "task-x" / "config.yaml"}[place_of]
    if not file.exists():
        config([str((tmp_path / "tools").resolve())], file)
    monkeypatch.setenv("MOSHPIT_CONFIG", str(file))

    async def go():
        with pytest.raises(RunError, match="outside every project"):
            await env.mgr.start_run("demo", "A-05", env.task())
    run(go())


@pytest.mark.parametrize("loop", [False, True])
def test_a_linked_config_outside_every_project_works_and_a_link_loop_stops_the_start(env, tmp_path, monkeypatch, loop):
    (tmp_path / "tools").mkdir()
    config([str((tmp_path / "tools").resolve())], tmp_path / "dotfiles" / "moshpit.yaml")
    link = tmp_path / "config.yaml"
    link.symlink_to(link if loop else "dotfiles/../dotfiles/moshpit.yaml")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(link))

    async def refused():
        with pytest.raises(RunError, match="cannot be found") as e:
            await env.mgr.start_run("demo", "A-05", env.task())
        assert e.value.code == "READ_PATHS" and str(tmp_path) not in e.value.message
    if loop:
        return run(refused())
    assert str((tmp_path / "tools").resolve()) in readable(env)


def test_the_config_file_that_was_checked_is_the_one_read(env, tmp_path, monkeypatch):
    from moshpit.runs.manager import extra_read_paths
    from moshpit.sandbox import steps_to
    for name in ("checked", "swapped"):
        (tmp_path / name).mkdir()
        config([str((tmp_path / name).resolve())], tmp_path / f"{name}.yaml")
    link = tmp_path / "config.yaml"
    link.symlink_to("checked.yaml")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(link))
    swaps = []

    def swap(frame, event, arg):  # the link changes at the moment the check of the way to the file ends
        if event == "return" and frame.f_code is steps_to.__code__ and not swaps:
            swaps.append(link.unlink())
            link.symlink_to("swapped.yaml")
    sys.setprofile(swap)
    try:
        paths = extra_read_paths(env.conn, tmp_path / "data")
    finally:
        sys.setprofile(None)
    assert swaps and paths == (str((tmp_path / "checked").resolve()),)


def test_without_the_sandbox_the_setting_is_not_read(env, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    config("wrong")

    async def go():
        await env.mgr.start_run("demo", "A-05", env.task())
        await env.until(lambda: env.sdk.clients)
        await env.mgr.kill_all()
        await env.until(lambda: not env.mgr.live)
    run(go())
