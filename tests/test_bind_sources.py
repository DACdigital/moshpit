"""A bind source that an agent can influence (a `.venv` it replaced by a symlink, a `.git` file it rewrote) is checked
before it is bound: a symlinked source is refused, and no source may be HOME, the root or a secret. One table over
every caller of the bind code x (a normal dir, a symlink to HOME, a symlink to a secret dir). FAKE home and secrets."""

import asyncio
import os
from pathlib import Path

import pytest

from moshpit import sandbox
from moshpit.flow import deps


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text("FAKE-key")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "user_net_tool", lambda: ("pasta", "pasta"))  # nothing runs: _run_group is replaced
    wt = tmp_path / "wt"
    wt.mkdir()
    normal = tmp_path / "tools"
    normal.mkdir()
    ran: list[list[str]] = []
    monkeypatch.setattr(sandbox, "_run_group",
                        lambda argv, **k: ran.append(list(argv)) or sandbox.RunResult(0, stdout="ran"))

    class W:
        pass
    w = W()
    w.home, w.wt, w.normal, w.ran, w.tmp = home, wt, normal, ran, tmp_path
    return w


def bound(argv: list[str]) -> list[str]:
    """The sources of every bind in a bwrap command line."""
    return [argv[i + 1] for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]


def target_of(w, kind: str) -> Path:
    elsewhere = w.tmp / "elsewhere"  # a plain dir that the agent points a link at: not HOME, not a secret
    elsewhere.mkdir(exist_ok=True)
    return {"normal": w.normal, "elsewhere": elsewhere, "home": w.home, "secret": w.home / ".ssh"}[kind]


def planted(w, kind: str, name: str) -> Path:
    """A path the agent controls: the dir itself for `normal`, otherwise a symlink to HOME or to the secret dir."""
    if kind == "normal":
        return w.normal
    link = w.tmp / name
    link.symlink_to(target_of(w, kind))
    return link


# Each caller returns (refused: bool, sources bound).
def _via_rw(w, p):
    try:
        return False, bound(sandbox.build_bwrap(["true"], cwd=w.wt, kind="deps", rw=[p]))
    except sandbox.BindRefused:
        return True, []


def _via_ro(w, p):
    try:
        return False, bound(sandbox.build_bwrap(["true"], cwd=w.wt, kind="render", ro=[p]))
    except sandbox.BindRefused:
        return True, []


def _via_cwd(w, p):
    try:
        return False, bound(sandbox.build_bwrap(["true"], cwd=p, kind="test"))
    except sandbox.BindRefused:
        return True, []


def _via_run_rw(w, p):
    r = sandbox.run_project_command(["true"], kind="deps", cwd=w.wt, timeout=5, rw=[p])
    return r.limit == "unavailable" and bool(r.reason), [s for a in w.ran for s in bound(a)]


def _via_run_ro(w, p):
    r = sandbox.run_project_command(["true"], kind="render", cwd=w.wt, timeout=5, ro=[p])
    return r.limit == "unavailable" and bool(r.reason), [s for a in w.ran for s in bound(a)]


def _via_deps(w, p):
    """deps binds repo/.venv read-write: an agent can replace the `.venv` of a project by a symlink."""
    repo = w.tmp / "repo"
    repo.mkdir()
    (repo / ".venv").symlink_to(p) if p != w.normal else None
    code, out = asyncio.run(deps._run("true", cwd=str(repo)))
    return (code == 1 and out.startswith("did not run:")), [s for a in w.ran for s in bound(a)]


def _via_git_file(w, p):
    """The `.git` file of a worktree names the git dir; its common dir is bound read-only. Not refused (the run is
    fine without it), but never bound when it is HOME or a secret."""
    (w.wt / ".git").write_text(f"gitdir: {p}\n")
    return False, bound(sandbox.build_bwrap(["true"], cwd=w.wt, kind="test"))


CALLERS = {"rw": _via_rw, "ro": _via_ro, "cwd": _via_cwd, "run_project_command rw": _via_run_rw,
           "run_project_command ro": _via_run_ro, "deps .venv": _via_deps, "git file": _via_git_file}
# A symlinked source is refused with an error. The git file is data, not a source an operator named: it is left out.
REFUSES_SYMLINK = {"rw", "ro", "run_project_command rw", "run_project_command ro", "deps .venv"}


@pytest.mark.parametrize("kind", ["normal", "elsewhere", "home", "secret"])
@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_no_bind_source_is_a_symlink_to_home_or_a_secret(world, caller, kind):
    p = planted(world, kind, "link")
    refused, sources = CALLERS[caller](world, p)
    home, secret = str(world.home), str(world.home / ".ssh")
    assert home not in sources and secret not in sources, (caller, kind, sources)
    assert not any(Path(s).is_relative_to(world.home) for s in sources), (caller, kind, sources)
    if kind == "normal":
        assert not refused, (caller, kind)
        if caller in ("rw", "ro", "run_project_command rw", "run_project_command ro"):
            assert str(world.normal) in sources
    elif caller in REFUSES_SYMLINK:
        assert refused, (caller, kind, "a symlinked source must be refused with an error")


@pytest.mark.parametrize("kind", ["home", "secret"])
def test_a_read_write_source_that_is_home_or_a_secret_is_refused_not_skipped(world, kind):
    """The same checks as for read-only: HOME and a secret are never bound; for read-write that is an error."""
    refused, sources = _via_rw(world, target_of(world, kind))
    assert refused and not sources


@pytest.mark.parametrize("kind", ["home", "secret"])
def test_a_read_only_source_that_is_home_or_a_secret_is_not_bound(world, kind):
    refused, sources = _via_ro(world, target_of(world, kind))
    assert str(target_of(world, kind)) not in sources


def test_a_symlinked_source_in_the_middle_of_the_path_is_refused_too(world):
    """`link/sub` where `link` leads to HOME: lstat of the last part says it is a dir, the resolve leads into HOME."""
    link = world.tmp / "mid"
    link.symlink_to(world.home)
    refused, sources = _via_rw(world, link / ".ssh")
    assert refused and not sources
    assert os.path.realpath(link / ".ssh") == str(world.home / ".ssh")
