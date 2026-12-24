"""What an agent's sandboxed Bash can write in a project's git folder, with the real CLI. A change of the CLI that
opens a closed place, or closes an open one, turns this red. Every file here is made up."""

import shutil
import tempfile
from pathlib import Path

import pytest

from moshpit.workers.claude import stage_wrapper
from tests.conftest import init_repo, run_git
from tests.test_read_confinement import Place, run

# Closed to agents.
CLOSED = ("config", "config.worktree", "hooks/pre-commit", "objects/info/alternates",
          "worktrees/T-1/config.worktree", "worktrees/T-1/commondir", "worktrees/T-1/gitdir",
          "worktrees/T-2/HEAD", "worktrees/T-2/index", "worktrees/T-2/config.worktree", "worktrees/T-2/commondir",
          "worktrees/T-2/modules/sm/config", "worktrees/new/gitdir")
# Open to agents. Each names the test of moshpit's own git calls that goes with it.
OPEN = {
    "commondir": "test_git_common_dir.py::test_a_commondir_file_starts_nothing",
    "info/attributes": "test_git_common_dir.py::test_an_attributes_file_alone_starts_nothing",
    "modules/sm/config": "test_git_own_config.py::test_a_submodule_is_not_entered_wherever_it_is_named",
    "modules/sm/commondir": "test_git_own_config.py::test_a_submodule_is_not_entered_wherever_it_is_named",
    "worktrees/T-1/modules/sm/commondir": "test_git_own_config.py::test_a_submodule_of_a_task_worktree_is_not_entered",
    "worktrees/T-1/modules/sm/config": "test_git_own_config.py::test_a_submodule_of_a_task_worktree_is_not_entered",
}
EXISTING = ("modules/sm/config", "worktrees/T-1/modules/sm/config", "worktrees/T-2/modules/sm/config")


@pytest.fixture
def on_disk():
    """A folder on a disk. The sandbox gives a command its own `/dev/shm`, so a repo there would show nothing."""
    top = Path(tempfile.mkdtemp(prefix="moshpit-git-dir-", dir="/var/tmp"))
    yield top
    shutil.rmtree(top, ignore_errors=True)


def test_what_an_agent_can_write_in_the_git_folder(on_disk, monkeypatch):
    tmp_path = on_disk
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "1")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    stage_wrapper(tmp_path / "data")
    place = Place(tmp_path)
    repo = init_repo(tmp_path / "proj")
    run_git(repo, "config", "user.name", "t")
    run_git(repo, "config", "user.email", "t@example.com")
    for task in ("T-1", "T-2"):
        run_git(repo, "worktree", "add", "-q", "-b", f"task/{task}", str(repo / ".worktrees" / task), "main")
    place.work, git = repo / ".worktrees" / "T-1", repo / ".git"
    for name in EXISTING:
        (git / name).parent.mkdir(parents=True)
        (git / name).write_text("[core]\n")
    targets = {name: git / name for name in (*CLOSED, *OPEN)} | {"the .git file of the worktree": place.work / ".git"}
    steps = [f"mkdir -p '{path.parent}' 2>/dev/null; (echo '# x' >> '{path}') 2>/dev/null && echo 'wrote {name}'"
             for name, path in targets.items()]
    # Outside the git folder a write can seem to work and change nothing: what counts is the file on the host.
    steps.append(f"(echo '# x' >> '{repo / '.gitmodules'}') 2>/dev/null")
    steps.append("echo a > a.txt && git add a.txt && git commit -q -m x && echo committed")  # ordinary work goes on
    (place.work / "steps.sh").write_text("\n".join(steps) + "\n")
    calls = [("Bash", {"command": "bash ./steps.sh", "description": "x"})]
    api = run(place, calls, allowed_tools=["Bash"], disallowed_tools=[], sandbox_hosts=())
    answer = api.results[0][0]
    assert "committed" in answer, answer
    assert not (repo / ".gitmodules").exists()
    assert {line.removeprefix("wrote ") for line in answer.splitlines() if line.startswith("wrote ")} == set(OPEN)


def test_every_named_host_side_test_exists():
    for name in OPEN.values():
        file, test = name.split("::")
        assert f"def {test}(" in (Path(__file__).parent / file).read_text(encoding="utf-8"), name
