"""The runner around the call: a fresh scratch dir per call, the host spawn limits (timeout, output cap, group kill),
error text that names no host path or URL, the git version at start, the agent mount table, the known_hosts file
checks, and two structural rules (the test seams are never set by src, and a replace ref in packed-refs is refused).
FAKE values only."""

import ast
import inspect
import logging
import os
import stat
import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe, sandbox
from moshpit.workers import claude
from tests.test_gitsafe_runner import FAKE_PARENT_ENV, _key, _known_hosts, make_mirror
from tests.waiting import until

URL = "ssh://git@fake.invalid/org/toy.git"
FAKE_PATH = "/fake/host/path/for-the-test"


@pytest.fixture
def mirror(tmp_path):
    return make_mirror(tmp_path)


@pytest.fixture(autouse=True)
def _git_is_new_enough(monkeypatch):
    monkeypatch.setattr(gitsafe, "_version_ok", None, raising=False)
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.43.0", raising=False)


def _ssh(tmp_path, body: str) -> Path:
    """A fake `ssh` (named ssh, so git does not probe it) that runs `body` and fails."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    prog = tmp_path / "bin" / "ssh"
    prog.write_text(f"#!/bin/sh\n{body}\nexit 255\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    return prog


def _remote(mirror, tmp_path, monkeypatch, body: str, **kw):
    monkeypatch.setattr(gitsafe, "SSH", str(_ssh(tmp_path, body)))
    return gitsafe.run_remote(mirror, "ls-remote", refs=[URL], key=_key(tmp_path), known_hosts=_known_hosts(tmp_path),
                              **kw)


# ---------------------------------------------------------------- HOME and TMPDIR: a fresh empty dir per call

def _probe(tmp_path) -> tuple[str, Path]:
    log = tmp_path / "home.log"
    return (f'echo "HOME=$HOME" >> \'{log}\'; ls -A "$HOME" | wc -l >> \'{log}\'; touch "$HOME/leftover"'), log


def test_two_calls_get_different_scratch_dirs_and_each_is_removed(mirror, tmp_path, monkeypatch):
    body, log = _probe(tmp_path)
    _remote(mirror, tmp_path, monkeypatch, body)
    _remote(mirror, tmp_path, monkeypatch, body)
    lines = log.read_text().splitlines()
    homes = [ln[5:] for ln in lines if ln.startswith("HOME=")]
    assert len(homes) == 2 and homes[0] != homes[1]
    assert not any(os.path.exists(h) for h in homes)


def test_a_file_one_call_leaves_is_not_seen_by_the_next(mirror, tmp_path, monkeypatch):
    body, log = _probe(tmp_path)
    for _ in range(3):
        _remote(mirror, tmp_path, monkeypatch, body)
    counts = [ln for ln in log.read_text().splitlines() if not ln.startswith("HOME=")]
    assert [c.strip() for c in counts] == ["0", "0", "0"]


def test_the_scratch_is_removed_after_a_timeout_too(mirror, tmp_path, monkeypatch):
    body, log = _probe(tmp_path)
    with pytest.raises(gitsafe.RunnerTimeout):
        _remote(mirror, tmp_path, monkeypatch, body + "; sleep 60", timeout=0.5)
    home = log.read_text().splitlines()[0][5:]
    assert not os.path.exists(home)


def test_a_scratch_the_caller_names_must_be_empty(mirror, tmp_path, monkeypatch):
    dirty = tmp_path / "dirty"
    dirty.mkdir(mode=0o700)
    (dirty / "left-over").write_text("x")
    monkeypatch.setattr(gitsafe.subprocess, "Popen", lambda *a, **k: pytest.fail("git was started"))
    monkeypatch.setattr(gitsafe.subprocess, "run", lambda *a, **k: pytest.fail("git was started"))
    with pytest.raises(gitsafe.ScratchRefused):
        gitsafe.run_mirror(mirror, "rev-parse", scratch=dirty)
    with pytest.raises(gitsafe.ScratchRefused):
        gitsafe.run_mirror(mirror, "rev-parse", scratch=tmp_path / "missing")
    link = tmp_path / "link"
    (tmp_path / "real").mkdir(mode=0o700)
    link.symlink_to(tmp_path / "real")
    with pytest.raises(gitsafe.ScratchRefused):
        gitsafe.run_mirror(mirror, "rev-parse", scratch=link)
    assert (dirty / "left-over").exists()  # the runner never empties what it did not make for itself


def test_a_scratch_owned_by_someone_else_is_refused(mirror, tmp_path, monkeypatch):
    mine = tmp_path / "theirs"
    mine.mkdir(mode=0o700)
    real = os.lstat

    def lstat(path, *a, **k):
        st = real(path, *a, **k)
        if str(path) != str(mine):
            return st
        fields = list(st)
        fields[stat.ST_UID] += 1
        return os.stat_result(fields)

    monkeypatch.setattr(gitsafe.os, "lstat", lstat)
    with pytest.raises(gitsafe.ScratchRefused):
        gitsafe.run_mirror(mirror, "rev-parse", scratch=mine)


def test_an_empty_scratch_the_caller_names_is_used_and_left_empty(mirror, tmp_path, monkeypatch):
    mine = tmp_path / "mine"
    mine.mkdir(mode=0o700)
    body, log = _probe(tmp_path)
    _remote(mirror, tmp_path, monkeypatch, body, scratch=mine)
    assert log.read_text().splitlines()[0] == f"HOME={mine}"
    assert mine.is_dir() and not list(mine.iterdir())  # the caller's dir stays, emptied: the next call can use it
    _remote(mirror, tmp_path, monkeypatch, body, scratch=mine)


# ---------------------------------------------------------------- host spawn: timeout, output cap, group kill


LOCAL_RUNNERS = ["run_mirror", "run_objects"]  # both check a call before they look at the folder


@pytest.mark.parametrize("bad", [None, 0, -1, float("inf"), float("nan"), "5", True])
def test_a_host_call_needs_a_real_timeout(bad, mirror, tmp_path):
    for run in LOCAL_RUNNERS:
        with pytest.raises(gitsafe.ArgRefused):
            getattr(gitsafe, run)(mirror, "rev-parse", timeout=bad)
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_remote(mirror, "ls-remote", refs=[URL], key=_key(tmp_path), known_hosts=_known_hosts(tmp_path),
                           timeout=bad)


@pytest.mark.parametrize("bad", [None, 0, -1, True, "10", 1.5])
def test_a_host_call_needs_a_real_output_cap(bad, mirror, tmp_path):
    for run in LOCAL_RUNNERS:
        with pytest.raises(gitsafe.ArgRefused):
            getattr(gitsafe, run)(mirror, "rev-parse", max_output=bad)
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_remote(mirror, "ls-remote", refs=[URL], key=_key(tmp_path), known_hosts=_known_hosts(tmp_path),
                           max_output=bad)


def test_a_timeout_kills_the_whole_process_group(mirror, tmp_path, monkeypatch):
    """At the timeout the whole process group is killed: the helper the script started dies with the group that
    started it. Only an attempt whose helper started before the kill proves that: on a loaded machine the kill can
    land first and the script never wrote its pid, so the attempt exercised nothing. The test waits for an attempt
    that exercised the promise -- the call timed out and the helper is registered -- and then waits for the helper
    to be gone. Each call keeps its short timeout; the wait is for the attempt, not a longer limit."""
    pidfile = tmp_path / "child.pid"
    body = f"sleep 120 & echo $! > '{pidfile}'; wait"

    def attempt() -> int | None:
        """One timed call: the helper's pid when the call timed out and its script wrote the pid before the kill;
        None when the attempt exercised nothing -- the call did not time out, or the kill landed before the write
        and the pidfile is missing or holds no pid. The file is unlinked first, so a pid in it is this attempt's."""
        pidfile.unlink(missing_ok=True)
        try:
            _remote(mirror, tmp_path, monkeypatch, body, timeout=0.5)
        except gitsafe.RunnerTimeout:
            pass
        else:
            return None
        try:
            return int(pidfile.read_text())
        except (OSError, ValueError):
            return None

    pid = until(attempt, "an attempt that timed out and registered its helper before the kill")

    def gone() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    until(gone, "the helper that ssh left behind is killed with its group")


def test_the_timeout_text_is_fixed(mirror, tmp_path, monkeypatch):
    with pytest.raises(gitsafe.RunnerTimeout) as e:
        _remote(mirror, tmp_path, monkeypatch, "sleep 60", timeout=0.3)
    assert str(e.value) == gitsafe.RunnerTimeout.TEXT
    assert "ssh" not in str(e.value) and "fake.invalid" not in repr(e.value) and str(tmp_path) not in repr(e.value)


def test_a_flood_of_output_is_capped_and_refused(mirror, tmp_path, monkeypatch):
    flood = "head -c 400000 /dev/zero | tr '\\0' 'x' >&2"
    with pytest.raises(gitsafe.OutputTooLarge) as e:
        _remote(mirror, tmp_path, monkeypatch, flood, max_output=10_000, timeout=30)
    assert str(e.value) == gitsafe.OutputTooLarge.TEXT
    assert "xxxx" not in str(e.value)


def test_a_mirror_call_is_capped_too(mirror, monkeypatch):
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.43.0")
    with pytest.raises(gitsafe.OutputTooLarge):
        gitsafe.run_mirror(mirror, "cat-file", "-p", refs=["main"], max_output=10, timeout=30)


def test_a_fast_process_that_crosses_the_cap_is_still_flagged(tmp_path):
    """It may exit before the first poll: the cap is judged when the pipes are drained, not only while it runs."""
    for _ in range(40):
        r = sandbox.run_host_group(["/bin/sh", "-c", "head -c 5000 /dev/zero"], cwd=tmp_path,
                                   env={"PATH": "/usr/bin:/bin"}, timeout=30, max_output=100)
        assert r.limit == "output" and r.returncode is None


def test_the_default_cap_is_the_sandbox_default():
    assert gitsafe.MAX_OUTPUT == sandbox.DEFAULT_MAX_OUTPUT


def test_importing_the_sandbox_first_works():
    """sandbox and gitsafe import each other's names: either one may be the first import."""
    r = subprocess.run(["python", "-I", "-c", "import moshpit.sandbox, moshpit.gitsafe"], capture_output=True,
                       text=True, env={"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(gitsafe.__file__).parents[1])})
    assert r.returncode == 0, r.stderr


def test_output_under_the_cap_is_returned_whole(mirror):
    r = gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", max_output=1000)
    assert (r.returncode, r.stdout.strip()) == (0, "true")


def test_input_reaches_git(mirror):
    r = gitsafe.run_mirror(mirror, "mktree", input="")
    assert r.returncode == 0 and len(r.stdout.strip()) == 40


# ---------------------------------------------------------------- errors name no host path and no URL


def _worktree_repo(tmp_path):
    from tests.conftest import init_repo
    return init_repo(tmp_path / "proj")


def test_a_cwd_that_is_no_worktree_raises_a_runner_error_without_the_path(tmp_path, caplog):
    repo = _worktree_repo(tmp_path)
    elsewhere = tmp_path / "fake-elsewhere-dir"
    elsewhere.mkdir()
    with caplog.at_level(logging.DEBUG), pytest.raises(gitsafe.AgentRepoRefused) as e:
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head", cwd=elsewhere)
    assert not isinstance(e.value, ValueError)
    assert str(e.value) == gitsafe.AgentRepoRefused.TEXT
    for part in (str(tmp_path), "fake-elsewhere-dir", "proj"):
        assert part not in str(e.value) and part not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__
    assert not any(part in r.getMessage() for r in caplog.records for part in (str(tmp_path), "fake-elsewhere-dir"))


def test_a_repo_that_is_not_a_checkout_raises_the_same_error(tmp_path):
    with pytest.raises(gitsafe.AgentRepoRefused) as e:
        gitsafe.run_agent(tmp_path / "nothing-here", "rev-parse", "HEAD", operation="read_head")
    assert "nothing-here" not in str(e.value)


def test_a_sandbox_timeout_is_a_runner_error_with_fixed_text(tmp_path, monkeypatch, caplog):
    repo = _worktree_repo(tmp_path)

    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(["bwrap", FAKE_PATH, URL], 20)

    monkeypatch.setattr(sandbox, "run_project_command", boom)
    with caplog.at_level(logging.DEBUG), pytest.raises(gitsafe.RunnerTimeout) as e:
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head")
    assert str(e.value) == gitsafe.RunnerTimeout.TEXT
    for part in (FAKE_PATH, "fake.invalid", "bwrap"):
        assert part not in str(e.value) and part not in repr(e.value)
        assert not any(part in r.getMessage() for r in caplog.records)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_a_sandbox_value_error_is_a_runner_error_without_its_text(tmp_path, monkeypatch):
    repo = _worktree_repo(tmp_path)

    def boom(cmd, **kw):
        raise ValueError(f"{FAKE_PATH} is not allowed")

    monkeypatch.setattr(sandbox, "run_project_command", boom)
    with pytest.raises(gitsafe.AgentRepoRefused) as e:
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head")
    assert FAKE_PATH not in str(e.value) and FAKE_PATH not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


@pytest.mark.parametrize("limit,exc", [("timeout", "RunnerTimeout"), ("output", "OutputTooLarge")])
def test_a_sandbox_limit_maps_to_its_runner_error(limit, exc, tmp_path, monkeypatch):
    repo = _worktree_repo(tmp_path)
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: sandbox.RunResult(None, stdout=FAKE_PATH, limit=limit, reason=FAKE_PATH))
    with pytest.raises(getattr(gitsafe, exc)) as e:
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head")
    assert FAKE_PATH not in str(e.value)


def test_a_sandbox_result_without_an_exit_code_and_without_a_limit_is_an_error(tmp_path, monkeypatch):
    repo = _worktree_repo(tmp_path)
    monkeypatch.setattr(sandbox, "run_project_command", lambda cmd, **kw: sandbox.RunResult(None))
    with pytest.raises(gitsafe.RunnerError):
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head")


def test_a_git_that_cannot_start_is_a_runner_error_without_the_path(mirror, monkeypatch):
    def boom(argv, **kw):
        raise FileNotFoundError(2, "No such file", FAKE_PATH)

    monkeypatch.setattr(sandbox, "run_host_group", boom)
    with pytest.raises(gitsafe.RunnerError) as e:
        gitsafe.run_mirror(mirror, "rev-parse")
    assert FAKE_PATH not in str(e.value) and FAKE_PATH not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_a_failing_ssh_error_names_neither_the_url_nor_the_key_path(mirror, tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG), pytest.raises(gitsafe.RunnerTimeout) as e:
        _remote(mirror, tmp_path, monkeypatch, "sleep 60", timeout=0.3)
    for part in ("fake.invalid", str(tmp_path), "push.key", "/k"):
        assert part not in str(e.value) and part not in repr(e.value.args)
        assert not any(part in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- git older than 2.43: no agent starts, and it says why


def test_an_old_git_shows_on_the_sandbox_status_and_no_agent_starts(monkeypatch):
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.42.0")
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    monkeypatch.setattr(claude.project_sandbox, "available", lambda: (True, ""))
    s = claude.sandbox_status()
    assert s["ok"] is False and "2.43" in s["message"] and "No agent run starts" in s["message"]
    with pytest.raises(claude.SandboxUnavailable, match=r"2\.43"):
        claude.sandbox_settings(())


def test_a_new_enough_git_leaves_the_status_alone(monkeypatch):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    monkeypatch.setattr(claude.project_sandbox, "available", lambda: (True, ""))
    assert claude.sandbox_status()["ok"] is True


# ---------------------------------------------------------------- agent mode: the operation sets the mounts


def _mounts(op, tmp_path):
    """The bwrap argv the real sandbox builds for the mounts `run_agent` asks for in `op`."""
    repo = _worktree_repo(tmp_path)
    seen = {}
    real = sandbox.run_project_command

    def capture(cmd, **kw):
        seen.update(kw)
        return sandbox.RunResult(0)

    sandbox.run_project_command = capture
    try:
        args = {"read_head": ["rev-parse", "HEAD"], "worktree": ["branch", "-D", "task/T-1"]}[op]
        gitsafe.run_agent(repo, *args, operation=op)
    finally:
        sandbox.run_project_command = real
    fds: list[int] = []
    try:
        argv = sandbox.build_bwrap(["true"], cwd=repo, kind="git", fds=fds, repo=repo, **{
            k: seen[k] for k in ("ro", "rw", "cwd_rw")})
    finally:
        for fd in fds:
            os.close(fd)
    return seen, argv


@pytest.mark.parametrize("op,cwd_rw,rw_binds", [("read_head", False, 0), ("worktree", True, 2)])
def test_each_operation_gets_its_own_mounts(op, cwd_rw, rw_binds, tmp_path):
    seen, argv = _mounts(op, tmp_path)
    assert seen["cwd_rw"] is cwd_rw
    assert argv.count("--bind-fd") == rw_binds, argv
    if op == "read_head":
        assert seen["rw"] == []  # a read gets nothing writable


def test_the_caller_names_no_mount_and_no_protocol():
    params = set(inspect.signature(gitsafe.run_agent).parameters)
    assert not params & {"ro", "rw", "cwd_rw", "protocols", "hide", "network"}
    assert inspect.signature(gitsafe.run_agent).parameters["operation"].default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        gitsafe.run_agent(Path("/fake/repo"), "rev-parse", "HEAD", operation="read_head", rw=["/fake/x"])
    with pytest.raises(TypeError):
        gitsafe.run_agent(Path("/fake/repo"), "rev-parse", "HEAD")


def test_an_unknown_operation_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "run_project_command", lambda *a, **k: pytest.fail("the sandbox was entered"))
    for op in ("sync", "", "READ_HEAD", "read_head ", None):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.run_agent(tmp_path, "rev-parse", "HEAD", operation=op)  # type: ignore[arg-type]


# ---------------------------------------------------------------- known_hosts: a private regular file of ours


def _refused(mirror, tmp_path, kh):
    with pytest.raises(gitsafe.HostKeyNotTrusted):
        gitsafe.run_remote(mirror, "ls-remote", refs=[URL], key=_key(tmp_path), known_hosts=kh)


def test_a_known_hosts_that_is_a_directory_is_refused(mirror, tmp_path):
    d = tmp_path / "kh-dir"
    d.mkdir(mode=0o600)
    _refused(mirror, tmp_path, d)


def test_a_known_hosts_that_is_a_symlink_to_a_good_file_is_refused(mirror, tmp_path):
    good = _known_hosts(tmp_path)
    link = tmp_path / "kh-link"
    link.symlink_to(good)
    _refused(mirror, tmp_path, link)


def test_a_known_hosts_that_is_a_fifo_is_refused(mirror, tmp_path):
    fifo = tmp_path / "kh-fifo"
    os.mkfifo(fifo, 0o600)
    _refused(mirror, tmp_path, fifo)


def test_a_known_hosts_owned_by_someone_else_is_refused(mirror, tmp_path, monkeypatch):
    kh = _known_hosts(tmp_path)
    real = os.lstat

    def lstat(path, *a, **k):
        st = real(path, *a, **k)
        if str(path) != str(kh):
            return st
        fields = list(st)
        fields[stat.ST_UID] += 1  # the file looks owned by someone else
        return os.stat_result(fields)

    monkeypatch.setattr(gitsafe.os, "lstat", lstat)
    _refused(mirror, tmp_path, kh)


@pytest.mark.parametrize("mode", [0o400, 0o640, 0o660, 0o666, 0o700, 0o644])
def test_a_known_hosts_that_is_not_0600_is_refused(mode, mirror, tmp_path):
    _refused(mirror, tmp_path, _known_hosts(tmp_path, mode))


# ---------------------------------------------------------------- refs and paths: an empty name is refused


@pytest.mark.parametrize("bad", ["", "-", "--", "-x", "a\0b", " ", "a b", "a\n"])
def test_an_empty_or_odd_ref_or_path_is_refused_by_the_runner(bad, mirror):
    for run in LOCAL_RUNNERS:
        with pytest.raises(gitsafe.ArgRefused):
            getattr(gitsafe, run)(mirror, "log", refs=[bad])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "log", refs=["main"], paths=[bad])


# ---------------------------------------------------------------- the test seams are never set by src


SEAMS = ("SSH", "EXTRA_PROTOCOLS", "KEYSCAN", "IMPORT_MAX_BYTES")


def _is_gitsafe(n: ast.AST) -> bool:
    return (isinstance(n, ast.Name) and n.id == "gitsafe") or (isinstance(n, ast.Attribute) and n.attr == "gitsafe")


def seam_writes(source: str, filename: str, *, own: bool = False) -> list[str]:
    """Every place `source` sets a gitsafe seam: `gitsafe.SSH = ..` (also augmented, annotated or `del`),
    `setattr`/`delattr` on gitsafe, `gitsafe.__dict__`, and a seam name imported from gitsafe and assigned. With
    `own` (the source is gitsafe.py itself) any assignment of a seam name counts, a `global` too, except the two
    module-level definitions."""
    tree = ast.parse(source)
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                and (n.module or "").split(".")[-1] == "gitsafe" for a in n.names if a.name in SEAMS}
    hits: list[str] = []
    definitions = {id(n) for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))} if own else set()

    def seam_target(t: ast.AST) -> str | None:
        for sub in ast.walk(t):
            if isinstance(sub, ast.Attribute) and sub.attr in SEAMS and (_is_gitsafe(sub.value) or own):
                return sub.attr
            if isinstance(sub, ast.Name) and (sub.id in imported or (own and sub.id in SEAMS)):
                return sub.id
        return None

    for node in ast.walk(tree):
        where = f"{filename}:{node.lineno}" if hasattr(node, "lineno") else filename
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)) and id(node) not in definitions:
            ts = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            hits += [f"{where} writes {s}" for s in (seam_target(t) for t in ts) if s]
        elif isinstance(node, ast.Global) and (own or imported):
            hits += [f"{where} global {n}" for n in node.names if n in SEAMS]
        elif isinstance(node, ast.Call):
            f = node.func
            fname = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if fname in ("setattr", "delattr") and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                    and node.args[1].value in SEAMS and (own or _is_gitsafe(node.args[0])):
                hits.append(f"{where} {fname}")
        elif isinstance(node, ast.Attribute) and node.attr == "__dict__" and _is_gitsafe(node.value):
            hits.append(f"{where} gitsafe.__dict__")
    return hits


@pytest.mark.parametrize("snippet,own", [
    ("gitsafe.SSH = '/x'", False), ("moshpit.gitsafe.SSH = '/x'", False),
    ("setattr(gitsafe, 'EXTRA_PROTOCOLS', ('file',))", False), ("delattr(gitsafe, 'SSH')", False),
    ("del gitsafe.SSH", False), ("gitsafe.EXTRA_PROTOCOLS += ('file',)", False),
    ("gitsafe.__dict__['SSH'] = '/x'", False),
    ("from moshpit.gitsafe import SSH\nSSH = '/x'", False),
    ("from moshpit.gitsafe import EXTRA_PROTOCOLS as E\nE = ()\nEXTRA_PROTOCOLS = ()", False),
    ("SSH = '/x'\ndef f():\n    global SSH\n    SSH = '/y'", True),
    ("def f():\n    global EXTRA_PROTOCOLS", True), ("EXTRA_PROTOCOLS: tuple = ()\nSSH += 'x'", True),
    ("def f():\n    setattr(sys.modules[__name__], 'SSH', 'x')", True),
])
def test_the_seam_detector_sees_each_way_to_set_a_seam(snippet, own):
    assert seam_writes(snippet, "x.py", own=own), snippet


@pytest.mark.parametrize("snippet", [
    "x = gitsafe.SSH\nif 'file' in gitsafe.EXTRA_PROTOCOLS: pass",
    "EXTRA_PROTOCOLS = ()  # another module's own constant",
    "from moshpit.gitsafe import MIN_GIT\nSSH = 'other'",
])
def test_the_seam_detector_ignores_a_read_and_another_modules_own_name(snippet):
    assert not seam_writes(snippet, "x.py"), snippet


def test_src_never_sets_a_test_seam():
    src = Path(gitsafe.__file__).resolve().parent
    own = [p for p in src.rglob("*.py") if p.name == "gitsafe.py"]
    assert len(own) == 1
    tree = ast.parse(own[0].read_text())
    assert {t.id for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))
            for t in ([n.target] if isinstance(n, ast.AnnAssign) else n.targets) if isinstance(t, ast.Name)} >= set(SEAMS)
    hits = []
    for p in sorted(src.rglob("*.py")):
        hits += seam_writes(p.read_text(), str(p.relative_to(src)), own=p == own[0])
    assert not hits, hits


# ---------------------------------------------------------------- refs/replace in packed-refs


def _packed(mirror: Path, *lines: str) -> None:
    (mirror / "packed-refs").write_text("# pack-refs with: peeled fully-peeled sorted \n" + "".join(
        ln + "\n" for ln in lines))


def test_a_replace_ref_in_packed_refs_is_refused(mirror):
    sha = "a" * 40
    _packed(mirror, f"{sha} refs/heads/main", f"{sha} refs/replace/{sha}")
    with pytest.raises(gitsafe.MirrorRefused, match="refs/replace") as e:
        gitsafe.check_mirror(mirror)
    assert e.value.category == "replace"


def test_a_peeled_line_and_plain_packed_refs_pass(mirror):
    sha = "a" * 40
    _packed(mirror, f"{sha} refs/heads/main", f"^{sha}", f"{sha} refs/tags/notreplace")
    gitsafe.check_mirror(mirror)


def test_a_packed_refs_that_is_a_symlink_is_refused(mirror, tmp_path):
    real = tmp_path / "elsewhere"
    real.write_text("# pack-refs\n")
    (mirror / "packed-refs").symlink_to(real)
    with pytest.raises(gitsafe.MirrorRefused) as e:
        gitsafe.check_mirror(mirror)
    assert e.value.category == "symlink"


def test_an_unreadable_packed_refs_is_refused(mirror, monkeypatch):
    """Root reads a mode-0 file, so the open itself fails here (the read error a real user would get)."""
    _packed(mirror)
    real_open = os.open

    def deny(path, *a, **kw):
        if Path(path).name == "packed-refs":
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(gitsafe.os, "open", deny)
    with pytest.raises(gitsafe.MirrorRefused, match="cannot be read") as e:
        gitsafe.check_mirror(mirror)
    assert str(mirror) not in str(e.value)


def test_the_fake_parent_env_does_not_leak_into_a_capped_call(mirror, monkeypatch):
    for k, v in FAKE_PARENT_ENV.items():
        monkeypatch.setenv(k, v)
    r = gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", max_output=1000)
    assert r.stdout.strip() == "true"
