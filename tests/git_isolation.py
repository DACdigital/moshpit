"""Pytest plugin: tests never read or write the real repo's git config or the person's global git config.

For the whole session:
- GIT_CONFIG_GLOBAL points at a scratch file with a FAKE identity, GIT_CONFIG_NOSYSTEM=1 (no system config);
- the working directory is a scratch dir and GIT_CEILING_DIRECTORIES is the scratch root, so a git call
  without `-C` finds no repository (and cannot reach the checkout, or a git config in it);
- the real repo's .git/config is snapshotted at start and compared at the end: a change fails the session.
Registered from tests/conftest.py. A test that needs git config uses a tmp repo with `-C` or `--file`.
"""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

FAKE_NAME = "moshpit tests"
FAKE_EMAIL = "tests@example.invalid"
GUARD_ENV = "MOSHPIT_GUARDED_GIT_CONFIG"  # tests of the guard itself point it at a scratch file
_OWN_ENV = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_CEILING_DIRECTORIES", "HOME", "XDG_CONFIG_HOME")

_state: dict = {}


def snapshot(path: Path) -> bytes | None:
    """The bytes of `path`, or None when it does not exist."""
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


_TRACKING_KEYS = (b"remote", b"merge", b"rebase", b"description")


def _without_branch_sections(data: bytes | None) -> bytes | None:
    """The config without the tracking keys (remote, merge, rebase, description) of its [branch "..."] sections.
    The repo is shared by every worktree, and a person or a worker running `git branch --track` or `git push -u`
    meanwhile adds those: they are not a test's doing. Other branch keys (pushRemote, ...) are still compared."""
    if data is None:
        return None
    keep, header = [], None  # header: the [branch "..."] line we are inside, else None
    for line in data.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(b"["):
            header = stripped if stripped.lower().startswith(b"[branch ") else None
            if header is None:
                keep.append(line)
        elif header is None:
            keep.append(line)
        elif stripped.split(b"=", 1)[0].strip().lower() not in _TRACKING_KEYS:
            keep.append(header + b" " + stripped + b"\n")  # a key that is not tracking: compared, with its header
    return b"".join(keep)


def is_worker(config) -> bool:
    """True inside a pytest-xdist worker. Only the controller compares the shared config: a worker that
    finished early would see another worker's writes."""
    return hasattr(config, "workerinput")


def is_controller(config) -> bool:
    """True in the pytest-xdist controller process (`-n 2` and up, not `-n 0`): it starts the workers, runs no test."""
    return not is_worker(config) and bool(getattr(config.option, "numprocesses", None))


def changed(path: Path, before: bytes | None) -> str | None:
    """A failure message when `path` no longer holds `before` (branch sections aside), else None."""
    now = snapshot(path)
    if now == before or _without_branch_sections(now) == _without_branch_sections(before):
        return None
    what = "was removed" if now is None else "was created" if before is None else "changed"
    return (f"the real repo's git config {what} during the test session: {path}\n"
            "A test wrote git config outside a tmp repo. Use `git -C <tmp>`, `--file` or `git -c`; "
            "never run `git config` without a scratch target.")


def _real_git_config(root: Path) -> Path | None:
    override = os.environ.get(GUARD_ENV)
    if override:
        return Path(override)
    r = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    return Path(r.stdout.strip(), "config") if r.returncode == 0 and r.stdout.strip() else None


def pytest_configure(config):
    if _state:
        return
    guarded = None if is_worker(config) else _real_git_config(Path(config.rootpath))
    if is_controller(config):
        # The controller runs no test. It must keep the real cwd: the workers start in it, and resolve the test paths
        # of the command line against it. Each worker sets up its own scratch below. Only the guard runs here.
        _state.update(scratch=None, guarded=guarded, before=snapshot(guarded) if guarded else None,
                      cwd=os.getcwd(), saved={})
        return
    scratch = Path(tempfile.mkdtemp(prefix="moshpit-git-isolation-")).resolve()
    (scratch / "cwd").mkdir()
    # HOME and XDG_CONFIG_HOME too: moshpit's git_env() drops GIT_CONFIG_*, so its git calls find the global
    # config through HOME. The same fake file is what both routes reach.
    (scratch / "home").mkdir()
    (scratch / "xdg").mkdir()
    gitconfig = scratch / "home" / ".gitconfig"
    # gc.auto and maintenance.auto off: a commit otherwise starts `git maintenance run --auto` detached, which
    # writes into .git/objects while a test or fixture deletes the repo.
    gitconfig.write_text(f"[user]\n\tname = {FAKE_NAME}\n\temail = {FAKE_EMAIL}\n[init]\n\tdefaultBranch = main\n"
                         "[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n")
    _state.update(
        scratch=scratch, guarded=guarded, before=snapshot(guarded) if guarded else None,
        cwd=os.getcwd(), saved={k: os.environ.get(k) for k in _OWN_ENV},
    )
    os.environ["HOME"] = str(scratch / "home")
    os.environ["XDG_CONFIG_HOME"] = str(scratch / "xdg")
    os.environ["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_CEILING_DIRECTORIES"] = str(scratch)
    os.chdir(scratch / "cwd")


def pytest_sessionfinish(session, exitstatus):
    if not _state:
        return
    guarded, before = _state["guarded"], _state["before"]
    problem = changed(guarded, before) if guarded else None
    os.chdir(_state["cwd"])
    for k, v in _state["saved"].items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    if _state["scratch"]:
        shutil.rmtree(_state["scratch"], ignore_errors=True)
    _state.clear()
    if problem:
        banner = "\n" + "!" * 70 + "\n" + problem + "\n" + "!" * 70 + "\n"
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            reporter.write(banner, red=True, bold=True)
        else:
            print(banner)
        session.exitstatus = 1
