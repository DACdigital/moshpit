"""Every git call on a project repo names the repo's own common git dir."""

import re
import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe
from moshpit.flow import gitio
from tests.conftest import init_repo, run_git
from tests.test_git_starts_no_program import every_call, made, plain  # noqa: F401  (fixture and helpers)

SRC = Path(gitsafe.__file__).parent


@pytest.fixture
def pointed(made, tmp_path):  # noqa: F811
    """(repo, worktree, marker, head): the repo has a `.git/commondir` that names another repo's git dir."""
    repo, marker, prog = made
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "side", str(wt), "main")
    head = run_git(repo, "rev-parse", "HEAD")
    other = init_repo(tmp_path / "other")
    run_git(other, "config", "core.fsmonitor", str(prog))
    run_git(other, "config", "filter.x.clean", str(prog))
    (other / ".git" / "info" / "attributes").write_text("* filter=x\n")
    (repo / ".git" / "commondir").write_text(f"{other / '.git'}\n")
    (repo / "README.md").write_text("changed\n")
    plain(repo, "status")
    assert marker.exists()  # git itself follows the file
    marker.unlink()
    return repo, wt, marker, head


def test_a_commondir_file_starts_nothing(pointed):
    repo, wt, marker, head = pointed
    every_call(repo, head)
    for tree in (repo, wt):
        gitio.git(tree, "status", "--porcelain", check=False)
        gitio.git_bytes(tree, "status", "--porcelain")
        try:
            gitio.head_blob(tree, "README.md")
        except gitio.GitReadError:
            pass
    assert not marker.exists()


def test_every_call_names_the_common_git_dir(made, tmp_path, monkeypatch):  # noqa: F811
    repo, _, _ = made
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "side", str(wt), "main")
    head = run_git(repo, "rev-parse", "HEAD")
    seen, real = [], subprocess.run

    def spy(argv, *a, **k):
        if argv[0] == "git":
            seen.append((argv, (k.get("env") or {}).get("GIT_COMMON_DIR")))
        return real(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    every_call(repo, head)
    gitio.git(wt, "status", "--porcelain")
    gitio.head_blob(wt, "README.md")
    assert len(seen) > 20
    assert [argv for argv, common in seen if common != str(repo.resolve() / ".git")] == []


def test_no_new_call_takes_the_env_without_the_common_dir():
    """A call on a project repo takes `gitsafe.host_env(repo)`. These take `git_env()` for a reason: the runner's own
    two, push.py's two (its call pins both git dirs itself) and `git init`, where there is no git dir yet. The runner's
    third is `run_new`: its git dir is one being made, which it names as the common dir too, never the project's."""
    found = {}
    for path in SRC.rglob("*.py"):
        n = len(re.findall(r"(?<!def )\bgit_env\(\)", path.read_text(encoding="utf-8")))
        if n:
            found[path.relative_to(SRC).as_posix()] = n
    assert found == {"gitsafe.py": 3, "integrations/push.py": 2, "template.py": 1}


def test_an_attributes_file_alone_starts_nothing(made):  # noqa: F811
    repo, marker, _ = made
    head = run_git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "info" / "attributes").write_text("* filter=x diff=x merge=x\n")
    (repo / "README.md").write_text("changed\n")
    every_call(repo, head)
    assert not marker.exists()


def layout(top, name):
    """A folder of the named repo layout, under `top`."""
    repo = init_repo(top / "r")
    if name == "subfolder":
        (repo / "d").mkdir()
        return repo / "d"
    if name in ("linked worktree", "relative pointer"):
        run_git(repo, "worktree", "add", "-q", "-b", "side", str(top / "wt"), "main")
        if name == "relative pointer":
            (top / "wt" / ".git").write_text("gitdir: ../r/.git/worktrees/wt\n")
        return top / "wt"
    if name.startswith("separate git dir"):
        where = top / ("worktrees" if name.endswith("worktrees") else "stores") / "g"
        where.parent.mkdir()
        run_git(top, "init", "-q", f"--separate-git-dir={where}", str(top / "sep"))
        return top / "sep"
    if name == "no gitdir line":
        (top / "odd").mkdir()
        (top / "odd" / ".git").write_text("../r/.git\n")
        return top / "odd"
    return repo


@pytest.mark.parametrize("name", ["main checkout", "subfolder", "linked worktree", "relative pointer",
                                  "separate git dir", "separate git dir under worktrees", "no gitdir line"])
def test_the_common_dir_is_the_one_git_names(tmp_path, name):
    folder = layout(tmp_path, name)
    git = subprocess.run(["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         capture_output=True, text=True)
    named = gitsafe.host_env(folder).get("GIT_COMMON_DIR")
    assert named == (git.stdout.strip() if git.returncode == 0 else None)
