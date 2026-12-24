"""Every git call on a project repo names the repo's own common git dir, so a `.git/commondir` file cannot lend it
the config of another folder."""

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
    """(repo, worktree, marker, head): the repo's `.git/commondir` names the git dir of another repo, whose config has
    programs."""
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
    two, push.py's two (its call pins both git dirs itself) and `git init`, where there is no git dir yet."""
    found = {}
    for path in SRC.rglob("*.py"):
        n = len(re.findall(r"(?<!def )\bgit_env\(\)", path.read_text(encoding="utf-8")))
        if n:
            found[path.relative_to(SRC).as_posix()] = n
    assert found == {"gitsafe.py": 2, "integrations/push.py": 2, "template.py": 1}


def test_an_attributes_file_alone_starts_nothing(made):  # noqa: F811
    """`.git/info/attributes` only picks a filter or a driver by name; the program is named by a config."""
    repo, marker, _ = made
    head = run_git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "info" / "attributes").write_text("* filter=x diff=x merge=x\n")
    (repo / "README.md").write_text("changed\n")
    every_call(repo, head)
    assert not marker.exists()
