"""A bind source that an agent can influence (a `.venv` it replaced by a symlink, a `.git` it made a symlink or a file
it rewrote, the working dir) is opened once, with no symlink anywhere in its path, checked on that open file, and
bound by its fd: no source may be HOME, the root, the data dir or a secret, and a swap after the check binds the
original. One table over every caller of the bind code x (a normal dir, a symlink to a plain dir, to HOME, to a
secret dir, to the data dir). FAKE home, data dir and secrets only."""

import os
import shutil
import stat
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.conftest import init_repo, run_git

SECRET = "FAKE-SECRET-VALUE-4711"


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text(SECRET)
    monkeypatch.setenv("HOME", str(home))
    data = tmp_path / "data"
    data.mkdir()
    (data / "mcp.token").write_text(SECRET)
    monkeypatch.setattr(sandbox, "_protected", [data])
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    wt = tmp_path / "wt"
    wt.mkdir()
    normal = tmp_path / "tools"
    normal.mkdir()
    ran: list[list[str]] = []
    # The fds are closed after the run: what they name is read while they are open.
    monkeypatch.setattr(sandbox, "_run_group",
                        lambda argv, **k: ran.append(bound(list(argv))) or sandbox.RunResult(0, stdout="ran"))

    class W:
        pass
    w = W()
    w.home, w.wt, w.normal, w.ran, w.tmp, w.data = home, wt, normal, ran, tmp_path, data
    return w


def bound(argv: list[str]) -> list[str]:
    """The real path of the source of every bind in a bwrap command line: a path bind is followed to where it leads
    (bwrap follows it too), an fd bind is read from the open fd."""
    out = []
    for i, a in enumerate(argv):
        if a in ("--bind", "--ro-bind"):
            out.append(os.path.realpath(argv[i + 1]))
        elif a in ("--bind-fd", "--ro-bind-fd"):
            out.append(os.readlink(f"/proc/self/fd/{argv[i + 1]}"))
    return out


def build(**kw) -> list[str]:
    fds: list[int] = []
    try:
        return bound(sandbox.build_bwrap(["true"], fds=fds, **kw))
    finally:
        for fd in fds:
            os.close(fd)


def target_of(w, kind: str) -> Path:
    elsewhere = w.tmp / "elsewhere"  # a plain dir that the agent points a link at: not HOME, not a secret
    elsewhere.mkdir(exist_ok=True)
    inside = w.home / ".ssh" / "sub"
    inside.mkdir(exist_ok=True)
    return {"normal": w.normal, "elsewhere": elsewhere, "home": w.home, "secret": w.home / ".ssh",
            "inside-secret": inside, "data": w.data}[kind]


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
        return False, build(cwd=w.wt, kind="deps", rw=[p])
    except sandbox.BindRefused:
        return True, []


def _via_ro(w, p):
    try:
        return False, build(cwd=w.wt, kind="render", ro=[p])
    except sandbox.BindRefused:
        return True, []


def _via_cwd(w, p):
    try:
        return False, build(cwd=p, kind="test")
    except sandbox.BindRefused:
        return True, []


def _via_run_rw(w, p):
    r = sandbox.run_project_command(["true"], kind="deps", cwd=w.wt, timeout=5, rw=[p])
    return r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED, [s for a in w.ran for s in a]


def _via_run_ro(w, p):
    r = sandbox.run_project_command(["true"], kind="render", cwd=w.wt, timeout=5, ro=[p])
    return r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED, [s for a in w.ran for s in a]


def _deps(w, p, relative: bool):
    """deps binds repo/.venv read-write: an agent can replace the `.venv` of a project by a symlink. deps itself is
    refused while the sandboxed network is off, so the row binds the venv as deps does, without the network."""
    repo = w.tmp / "repo"
    repo.mkdir()
    if p != w.normal:
        target = os.readlink(p)
        (repo / ".venv").symlink_to(os.path.relpath(target, repo) if relative else target)
    else:
        (repo / ".venv").mkdir()
    r = sandbox.run_project_command(["true"], kind="deps", cwd=repo, timeout=5, cwd_rw=False, rw=[repo / ".venv"])
    return r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED, [s for a in w.ran for s in a]


def _via_deps(w, p):
    return _deps(w, p, relative=False)


def _via_deps_relative(w, p):
    return _deps(w, p, relative=True)


def _project(w) -> Path:
    """The project repo, with `w.wt` as one of its linked worktrees (made once)."""
    if not hasattr(w, "proj"):
        w.proj = init_repo(w.tmp / "proj")
        w.wt.rmdir()
        run_git(w.proj, "worktree", "add", "-q", "-b", "t", str(w.wt), "main")
    return w.proj


def _via_git_file(w, p, cwd=None):
    """The `.git` file of a project's linked worktree names the git dir; only the git dir the project repo records for
    that worktree is accepted, and its common dir is bound read-only. `normal` keeps the file git wrote."""
    proj = _project(w)
    cwd = cwd or w.wt
    if p != w.normal:
        (cwd / ".git").write_text(f"gitdir: {p}\n")
    try:
        return False, build(cwd=cwd, kind="test", repo=proj)
    except sandbox.BindRefused:
        return True, []


def _dot_git(w, p, relative: bool):
    """The worktree's `.git` itself: a plain dir (a clone) for `normal`, else a symlink the agent made, like
    `ln -s ../home .git`."""
    if p == w.normal:
        (w.wt / ".git").mkdir()
    else:
        target = os.readlink(p)
        (w.wt / ".git").symlink_to(os.path.relpath(target, w.wt) if relative else target)
    try:
        return False, build(cwd=w.wt, kind="test")
    except sandbox.BindRefused:
        return True, []


def _via_dot_git_relative(w, p):
    return _dot_git(w, p, relative=True)


def _via_dot_git_absolute(w, p):
    return _dot_git(w, p, relative=False)


def _via_run_dot_git(w, p):
    """The same `.git` link through the runner: refused with the fixed text, nothing ran."""
    if p == w.normal:
        (w.wt / ".git").mkdir()
    else:
        (w.wt / ".git").symlink_to(os.path.relpath(os.readlink(p), w.wt))
    r = sandbox.run_project_command(["true"], kind="test", cwd=w.wt, timeout=5)
    return r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED, [s for a in w.ran for s in a]


def _via_dot_claude(w, p):
    """The `.claude` folder of a task, kept read-only over the worktree for the app of a builder's browser."""
    if p == w.normal:
        (w.wt / ".claude").mkdir()
    else:
        (w.wt / ".claude").symlink_to(os.readlink(p))
    try:
        return False, build(cwd=w.wt, kind="mobile", keep_ro=(".claude",))
    except sandbox.BindRefused:
        return True, []


def _via_path_dir(w, p):
    """A PATH dir is the operator's: a symlink is judged by where it leads, and that is what is bound (by fd)."""
    w.mp.setenv("PATH", f"{p}:{os.environ['PATH']}")
    try:
        return False, build(cwd=w.wt, kind="test")
    except sandbox.BindRefused:
        return True, []


def _via_toolchain(w, p):
    """uv's pythons under HOME: uv may link them, so a symlink is judged by where it leads, like a PATH dir."""
    tc = w.home / ".local" / "share" / "uv" / "python"
    tc.parent.mkdir(parents=True)
    if p == w.normal:
        tc.mkdir()
        w.normal = tc  # the dir that must be bound
    else:
        tc.symlink_to(os.readlink(p))
    try:
        return False, build(cwd=w.wt, kind="test")
    except sandbox.BindRefused:
        return True, []


# One row or more per bind source of sandbox.BIND_SOURCES (a test below checks that every source has a row).
CALLERS = {"rw": ("rw", _via_rw), "ro": ("ro", _via_ro), "cwd": ("cwd", _via_cwd),
           "run_project_command rw": ("rw", _via_run_rw), "run_project_command ro": ("ro", _via_run_ro),
           "deps .venv": ("rw", _via_deps), "deps .venv relative": ("rw", _via_deps_relative),
           "git file": ("git common dir", _via_git_file), ".git link relative": (".git", _via_dot_git_relative),
           ".git link absolute": (".git", _via_dot_git_absolute),
           "run_project_command .git link": (".git", _via_run_dot_git),
           "PATH dir": ("PATH dir", _via_path_dir), "toolchain": ("toolchain", _via_toolchain),
           ".claude link": (".claude", _via_dot_claude)}
# A symlink anywhere in a source path is refused with an error. The operator's own dirs (PATH, uv's pythons) are
# followed on purpose and then checked and bound by fd: a link to HOME or a secret is skipped, not bound.
FOLLOWED = {"PATH dir", "toolchain"}
NAMES_SOURCE = {"rw", "ro", "run_project_command rw", "run_project_command ro", "PATH dir", "toolchain"}
KINDS = ["normal", "elsewhere", "home", "secret", "inside-secret", "data"]


def test_every_bind_source_has_a_row():
    assert {src for src, _ in CALLERS.values()} == set(sandbox.BIND_SOURCES)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_no_bind_source_is_a_symlink_to_home_or_a_secret(world, monkeypatch, caller, kind):
    world.mp = monkeypatch
    p = planted(world, kind, "link")
    refused, sources = CALLERS[caller][1](world, p)
    assert not any(Path(s).is_relative_to(world.home / ".ssh") for s in sources), (caller, kind, sources)
    assert str(world.home) not in sources, (caller, kind, sources)
    assert not any(Path(s).is_relative_to(world.data) for s in sources), (caller, kind, sources)
    if kind == "normal":
        assert not refused, (caller, kind)
        if caller in NAMES_SOURCE:
            assert str(world.normal) in sources
        if ".git" in caller:
            assert str(world.wt / ".git") in sources
    elif caller not in FOLLOWED:
        assert refused, (caller, kind, "a symlinked source must be refused with an error")
        assert not sources, (caller, kind, sources)
    elif kind == "elsewhere":
        assert str(target_of(world, kind)) in sources and not refused


BIND_FLAGS = {"--bind", "--ro-bind", "--bind-try", "--ro-bind-try", "--dev-bind", "--dev-bind-try"}
# The only functions that may write a path bind: the fixed system dirs, the two probes that bind / to run `true`, and
# the network of run_beside, which binds / on / for moshpit's own launcher.
PATH_BIND_FUNCS = {"_bind_system", "available", "nested_available", "_own_network"}


def test_no_path_bind_outside_the_fixed_system_dirs():
    """Every source an agent can write is bound by fd: a path-bind flag appears nowhere in src/ but in the
    functions above. Every fd bind in build_bwrap names its source, and the names are sandbox.BIND_SOURCES."""
    import ast
    found, labels = set(), set()

    def visit(node, f: str, fn: str) -> None:
        """`fn` is the innermost function around `node`."""
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(n, f, n.name)
                continue
            if isinstance(n, ast.Constant) and n.value in BIND_FLAGS:
                found.add((f, fn))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "bind_fd":
                kw = {k.arg: k.value for k in n.keywords}
                assert isinstance(kw.get("source"), ast.Constant), ast.unparse(n)
                labels.add(kw["source"].value)
            visit(n, f, fn)

    for f in sorted(Path(sandbox.__file__).parent.rglob("*.py")):
        visit(ast.parse(f.read_text()), f.name, "<module>")
    assert {fn for _, fn in found} <= PATH_BIND_FUNCS and {f for f, _ in found} <= {"sandbox.py"}, found
    assert labels == set(sandbox.BIND_SOURCES), labels


@pytest.mark.parametrize("kind", ["home", "secret", "inside-secret", "data"])
def test_a_read_write_source_that_is_home_or_a_secret_is_refused_not_skipped(world, kind):
    """The same checks as for read-only: HOME and a secret are never bound; for read-write that is an error."""
    refused, sources = _via_rw(world, target_of(world, kind))
    assert refused and not sources


@pytest.mark.parametrize("kind", ["home", "secret", "inside-secret", "data"])
def test_a_read_only_source_that_is_home_or_a_secret_is_not_bound(world, kind):
    refused, sources = _via_ro(world, target_of(world, kind))
    assert str(target_of(world, kind)) not in sources


@pytest.mark.parametrize("caller", ["rw", "cwd"])
def test_home_named_through_a_symlinked_home_var_is_still_home(world, monkeypatch, caller):
    """$HOME is a link (`/home/u` -> `/var/home/u`) and the source is the real dir: no symlink in the source's path,
    and no path compare names it HOME. The open dir is HOME by identity, so it is refused."""
    link = world.tmp / "home-link"
    link.symlink_to(world.home)
    monkeypatch.setenv("HOME", str(link))
    refused, sources = CALLERS[caller][1](world, world.home)
    assert refused and not sources
    """`link/sub` where `link` leads to HOME: lstat of the last part says it is a dir, the resolve leads into HOME."""
    link = world.tmp / "mid"
    link.symlink_to(world.home)
    refused, sources = _via_rw(world, link / ".ssh")
    assert refused and not sources
    assert os.path.realpath(link / ".ssh") == str(world.home / ".ssh")


@pytest.mark.parametrize("where", ["home", "secret", "data", "root", "elsewhere/worktrees/x", "plain dir",
                                   "sibling repo", "sibling repo worktree", "home .git", "own repo, another worktree",
                                   "gitdir is a link", "registry link, file names the link",
                                   "registry link, file names its target", "registry dir link"])
def test_a_git_file_naming_a_dir_outside_a_git_common_dir_binds_nothing_of_it(world, where):
    """No symlink at all: the `.git` file of the project's worktree names HOME, a secret, the data dir, the root, a
    `worktrees/<id>` dir whose `commondir` leads elsewhere, a plain dir that is no git dir, another repo's git dir
    (one with a committed secret), a linked worktree's git dir of that other repo, a repo at HOME, or, from a dir the
    project does not list as a worktree, the git dir of one it does. Every one is refused and nothing of it is bound:
    only the git dir the project repo records for this worktree is accepted. A symlink anywhere is refused too: a
    `.git` file naming a link to the worktree's own git dir, and a `worktrees/<id>` of the project that is a link to
    another repo's git dir (whose `gitdir` file points back at the worktree), named either by the link or its target,
    or the project's whole `worktrees` dir that is a link to another repo's."""
    cwd = None
    proj = _project(world)
    other = world.tmp / "other"
    if where in ("sibling repo", "sibling repo worktree") or where.startswith("registry"):
        init_repo(other)
        (other / "secret.txt").write_text(SECRET)
        run_git(other, "add", ".")
        run_git(other, "commit", "-q", "-m", "secret")
    if where == "sibling repo":
        gitdir = other / ".git"
    elif where == "sibling repo worktree":
        run_git(other, "worktree", "add", "-q", "-b", "x", str(world.tmp / "other-wt"), "main")
        gitdir = other / ".git" / "worktrees" / "other-wt"
    elif where == "gitdir is a link":
        gitdir = world.tmp / "gitdir-link"
        gitdir.symlink_to(proj / ".git" / "worktrees" / world.wt.name)
    elif where.startswith("registry link"):
        cwd = world.tmp / "stray"  # listed only through the link below
        cwd.mkdir()
        run_git(other, "worktree", "add", "-q", "-b", "x", str(world.tmp / "other-wt"), "main")
        foreign = other / ".git" / "worktrees" / "other-wt"
        (foreign / "gitdir").write_text(f"{cwd / '.git'}\n")
        link = proj / ".git" / "worktrees" / "evil"
        link.symlink_to(foreign)
        gitdir = link if where.endswith("the link") else foreign
    elif where == "registry dir link":
        cwd = world.tmp / "stray"  # listed only in the other repo's registry, which the link below lends the project
        cwd.mkdir()
        run_git(other, "worktree", "add", "-q", "-b", "x", str(world.tmp / "other-wt"), "main")
        gitdir = other / ".git" / "worktrees" / "other-wt"
        (gitdir / "gitdir").write_text(f"{cwd / '.git'}\n")
        registry = proj / ".git" / "worktrees"
        registry.rename(proj / ".git" / "worktrees-was")
        registry.symlink_to(other / ".git" / "worktrees")
    elif where == "home .git":
        run_git(world.home, "init", "-q", "-b", "main")
        gitdir = world.home / ".git"
    elif where == "own repo, another worktree":
        run_git(proj, "worktree", "add", "-q", "-b", "u", str(world.tmp / "proj-wt2"), "main")
        gitdir = proj / ".git" / "worktrees" / "proj-wt2"
        cwd = world.tmp / "stray"  # not a worktree of the project: its `.git` borrows the one of proj-wt2
        cwd.mkdir()
    elif where == "root":
        gitdir = Path("/")
    elif where == "plain dir":
        gitdir = world.tmp / "plain"
        gitdir.mkdir()
    elif where == "elsewhere/worktrees/x":
        gitdir = world.tmp / "elsewhere" / "worktrees" / "x"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text(os.path.relpath(world.home, gitdir) + "\n")
    else:
        gitdir = target_of(world, where)
    refused, sources = _via_git_file(world, gitdir, cwd=cwd)
    assert refused, (where, sources)
    assert not any(Path(s).is_relative_to(world.home) or Path(s).is_relative_to(world.data)
                   or Path(s).is_relative_to(other) for s in sources)
    assert "/" not in sources and str(gitdir) not in sources, sources


def test_a_git_file_outside_the_project_is_refused_by_the_runner_with_the_fixed_text(world):
    proj = _project(world)
    other = init_repo(world.tmp / "other")
    (world.wt / ".git").write_text(f"gitdir: {other / '.git'}\n")
    r = sandbox.run_project_command(["true"], kind="test", cwd=world.wt, timeout=5, repo=proj)
    assert r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED and not world.ran
    assert str(other) not in r.reason


@pytest.mark.parametrize("kind", ["deps", "render"])
def test_a_git_file_with_no_project_repo_given_is_refused_by_the_runner_with_the_fixed_text(world, kind):
    """deps and render run with no project repo: a `.git` file in their working dir names a git dir that nothing can
    check, so the runner refuses it, and nothing runs."""
    (world.wt / ".git").write_text("gitdir: /etc\n")
    r = sandbox.run_project_command(["true"], kind=kind, cwd=world.wt, timeout=5)
    assert r.limit == "unavailable" and r.reason == sandbox.BIND_REFUSED and not world.ran
    assert "/etc" not in r.reason


def test_a_linked_worktree_binds_its_common_dir_and_git_file(world, tmp_path):
    repo = init_repo(tmp_path / "proj")
    wt = tmp_path / "proj-wt"
    run_git(repo, "worktree", "add", "-q", "-b", "t", str(wt), "main")
    sources = build(cwd=wt, kind="test", repo=repo)
    assert str(repo / ".git") in sources and str(wt / ".git") in sources and str(wt) in sources
    r = sandbox.run_project_command(["true"], kind="test", cwd=wt, timeout=5, repo=repo)
    assert r.limit is None and str(repo / ".git") in world.ran[0]


# A swap between the check and the spawn ------------------------------------------------------------------------------

needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def _swap(path: Path, to: Path) -> None:
    path.rename(path.with_name(path.name + "-was"))
    path.symlink_to(to)


@needs_bwrap
@pytest.mark.parametrize("which", ["cwd", "rw", "ro"])
def test_a_source_swapped_for_a_symlink_after_the_check_still_binds_the_original(tmp_path, monkeypatch, which):
    """The hook runs between the open of every source and the spawn: it renames the source and puts a symlink to the
    FAKE secret dir in its place. The command still sees the original dir, never the secret."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text(SECRET)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "_probe", {})
    wt = tmp_path / "wt"
    tree = tmp_path / "tree"
    for d in (wt, tree):
        d.mkdir()
        (d / "orig.txt").write_text(f"ORIGINAL-{d.name}")
    victim = {"cwd": wt, "rw": tree, "ro": tree}[which]
    real = sandbox._run_group

    def hook(argv, **k):
        _swap(victim, home / ".ssh")
        return real(argv, **k)
    monkeypatch.setattr(sandbox, "_run_group", hook)
    kw = {"rw": [tree]} if which == "rw" else {"ro": [tree]} if which == "ro" else {}
    kind = "render" if which == "ro" else "test"
    cmd = f"cat orig.txt '{tree}/orig.txt'; cat id '{tree}/id' '{home}/.ssh/id'; true"
    r = sandbox.run_project_command(["sh", "-c", cmd], kind=kind, cwd=wt, timeout=60, **kw)
    assert r.limit is None, (r.limit, r.reason, r.output)
    assert f"ORIGINAL-{victim.name}" in r.stdout and SECRET not in r.output, r.output


# A bwrap without --bind-fd ---------------------------------------------------------------------------------------------

def test_a_bwrap_without_bind_fd_is_refused_with_a_fixed_text(tmp_path, monkeypatch):
    """A bwrap that refuses --bind-fd and --ro-bind-fd (as before 0.8): nothing runs, and the reason names no path."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "bwrap"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in --bind-fd|--ro-bind-fd) '
                    'echo "bwrap: Unknown option $a" >&2; exit 1;; esac; done\nexit 0\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "_probe", {})
    ok, why = sandbox.available()
    assert not ok and why == sandbox.NO_BIND_FD, why
    r = sandbox.run_project_command(["true"], kind="test", cwd=tmp_path, timeout=5)
    assert r.limit == "unavailable" and r.reason == sandbox.NO_BIND_FD
    assert str(tmp_path) not in r.reason
