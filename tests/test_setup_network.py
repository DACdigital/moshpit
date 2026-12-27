"""A setup command shares this computer's network, behind the kernel rule of setup_guard. The commands after it have
none. Real bubblewrap and kernel; no test leaves the computer: the only server is the test's own, on a free port."""

import ast
import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from moshpit import privacy, sandbox, setup_guard
from moshpit.cli import main
from moshpit.workers import claude
from moshpit.worktree import WorktreeError, WorktreeManager

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
# asked of parts that are there without this change too, so the file loads and its tests fail on the base
REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
needs_kernel = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))
NO_KERNEL = "setup with internet needs a test kernel"

# Run inside the sandbox: what it can see and reach.
PROBE = """
import json, os, socket, sys
def connect():
    try:
        socket.create_connection(("127.0.0.1", int(sys.argv[1])), 5).close()
        return "open"
    except OSError as e:
        return type(e).__name__
def sockets():
    found = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            found.append((int(fd), os.readlink("/proc/self/fd/" + fd)))
        except OSError:
            pass  # the fd of the listing itself
    return sorted(fd for fd, what in found if fd > 2 or what.startswith("socket:"))
def resolv():
    try:
        return open("/etc/resolv.conf").read()
    except OSError:
        return None
print(json.dumps({"net": os.readlink("/proc/self/ns/net"), "server": connect(), "resolv": resolv(),
                  "fds": sockets(), "run": os.path.exists("/run/systemd")}))
"""


@pytest.fixture
def server():
    with socket.create_server(("127.0.0.1", 0)) as s:
        yield s.getsockname()[1]


def probe(cwd, server, kind="setup", **kw):
    r = sandbox.run_project_command(["/usr/bin/python3", "-I", "-c", PROBE, str(server)], kind=kind, cwd=cwd,
                                    timeout=60, **kw)
    assert r.returncode == 0, r.reason or r.output
    return json.loads(r.stdout)


@needs_kernel
def test_setup_shares_the_network_and_cannot_reach_a_local_server(tmp_path, server):
    said = probe(tmp_path, server, network="user")
    assert said["net"] == os.readlink("/proc/self/ns/net")
    assert said["server"] == "PermissionError"
    assert said["resolv"] == Path("/etc/resolv.conf").read_text()
    assert said["fds"] == [] and said["run"] is False


@needs_kernel
def test_the_command_after_setup_has_no_network(tmp_path, server):
    said = probe(tmp_path, server, kind="test")
    assert said["net"] != os.readlink("/proc/self/ns/net")
    assert said["server"] == "ConnectionRefusedError" and said["resolv"] is None


@needs_kernel
def test_setup_keeps_the_exit_code_and_output_of_the_command(tmp_path):
    r = sandbox.run_project_command(["sh", "-c", "echo out; echo err >&2; exit 7"], kind="setup", cwd=tmp_path,
                                    timeout=60, network="user")
    assert (r.returncode, r.stdout, r.stderr) == (7, "out\n", "err\n")


@needs_kernel
def test_a_missing_setup_program_fails_with_127(tmp_path):
    r = sandbox.run_project_command(["no-such-program"], kind="setup", cwd=tmp_path, timeout=60, network="user")
    assert r.returncode == 127 and "no-such-program" in r.stderr


@needs_kernel
def test_the_rule_loads_no_module_of_the_project(tmp_path):
    for name in ("ctypes.py", "struct.py", "platform.py"):
        (tmp_path / name).write_text("raise SystemExit(9)")
    r = sandbox.run_project_command(["true"], kind="setup", cwd=tmp_path, timeout=60, network="user")
    assert r.returncode == 0, r.output


@needs_kernel
def test_a_failed_setup_names_the_ports_setup_can_use(repo):
    with pytest.raises(WorktreeError) as e:
        WorktreeManager(repo, setup=["false"]).create("T-1")
    assert "failed (1; setup reaches only ports 53, 80 and 443)" in str(e.value)


@needs_kernel
def test_a_task_folder_is_made_with_setup(repo):
    wt = WorktreeManager(repo, setup=["touch", "ran.txt"]).create("T-1")
    assert (wt.path / "ran.txt").exists()


def test_on_a_refused_computer_no_setup_runs_and_nothing_is_written(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(setup_guard, "refusal", lambda: NO_KERNEL)
    r = sandbox.run_project_command(["touch", "ran.txt"], kind="setup", cwd=tmp_path, timeout=20, network="user")
    assert (r.limit, r.reason) == ("unavailable", NO_KERNEL) and not (tmp_path / "ran.txt").exists()
    with pytest.raises(WorktreeError, match=NO_KERNEL):
        WorktreeManager(repo, setup=["true"]).create("T-1")
    assert not (repo / ".worktrees" / "T-1").exists()
    assert NO_KERNEL in claude.sandbox_status()["notes"]


def test_the_shared_network_of_a_mobile_check_gets_no_resolver(tmp_path):
    fds: list[int] = []
    try:
        argv = sandbox.build_bwrap(["true"], cwd=tmp_path, kind="mobile", fds=fds, own_network=False)
    finally:
        for fd in fds:
            os.close(fd)
    assert "/etc/resolv.conf" not in argv


def test_package_installs_still_have_no_network(tmp_path):
    r = sandbox.run_project_command(["touch", "ran.txt"], kind="deps", cwd=tmp_path, timeout=20, network="user")
    assert r.limit == "unavailable" and r.reason == sandbox.NO_NETWORK
    assert not (tmp_path / "ran.txt").exists()


@pytest.mark.parametrize("port", [53, 80, 443])
def test_moshpit_does_not_serve_on_a_port_setup_can_reach(port, capsys):
    assert main(["serve", "--port", str(port)]) == 1
    assert f"port {port}" in capsys.readouterr().err


def test_only_the_sandbox_command_line_starts_the_rule():
    """The module runs only as the text the sandbox hands to the sandboxed Python. Others may only ask `refusal`."""
    used = {}
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(SRC).as_posix()
        if rel == "setup_guard.py" or "setup_guard" not in p.read_text():
            continue
        tree = ast.parse(p.read_text())
        imports = [a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names
                   if "setup_guard" in f"{getattr(n, 'module', '')}.{a.name}"]
        assert imports == ["setup_guard"], f"{rel}: import the module by its own name"
        used[rel] = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                     and isinstance(n.value, ast.Name) and n.value.id == "setup_guard"}
    assert used == {"sandbox.py": {"refusal", "__file__"}, "workers/claude.py": {"refusal"}}


def fake_setup(monkeypatch, *codes):
    """Setup commands that end with `codes` in turn and print a FAKE line."""
    left = iter(codes)
    monkeypatch.setattr(sandbox, "setup_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: sandbox.RunResult(next(left), stderr="FAKE private line"))


@pytest.mark.parametrize("cleaner", [privacy.agent_text, privacy.short_reason])
def test_an_agent_reads_no_output_of_a_failed_setup(repo, monkeypatch, cleaner):
    fake_setup(monkeypatch, 2)
    with pytest.raises(WorktreeError) as failed:
        WorktreeManager(str(repo), ".worktrees", "main", "true").create("T-1")
    assert "FAKE private line" in str(failed.value)  # the person reads it
    said = cleaner(str(failed.value))
    assert "FAKE" not in said and "setup command failed (2" in said


def test_a_failed_setup_leaves_nothing_that_blocks_the_next_try(repo, monkeypatch):
    fake_setup(monkeypatch, 1, 0)
    folders = WorktreeManager(str(repo), ".worktrees", "main", "true")
    with pytest.raises(WorktreeError, match="setup command failed"):
        folders.create("T-1")
    assert not (repo / ".worktrees" / "T-1").exists()
    assert folders.create("T-1").path.is_dir()


def test_a_folder_that_cannot_be_removed_is_said_with_the_first_error(repo, monkeypatch):
    folders = WorktreeManager(str(repo), ".worktrees", "main", "true")

    def locked(cmd, **kw):
        subprocess.run(["git", "-C", str(repo), "worktree", "lock", str(kw["cwd"])], check=True)
        return sandbox.RunResult(1, stderr="FAKE private line")

    monkeypatch.setattr(sandbox, "setup_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command", locked)
    with pytest.raises(WorktreeError) as failed:
        folders.create("T-1")
    said = str(failed.value)
    assert said.startswith("setup command failed (1") and "could not be removed" in said
    assert "its branch task/T-1" in said


def test_another_error_is_not_joined_when_the_folder_cannot_be_removed(repo, monkeypatch):
    def broken(cmd, **kw):
        subprocess.run(["git", "-C", str(repo), "worktree", "lock", str(kw["cwd"])], check=True)
        raise RuntimeError("FAKE other error")

    monkeypatch.setattr(sandbox, "setup_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command", broken)
    with pytest.raises(RuntimeError, match="FAKE other error"):
        WorktreeManager(str(repo), ".worktrees", "main", "true").create("T-1")
