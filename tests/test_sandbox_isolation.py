"""The bwrap sandbox of run_project_command, with real bwrap and real subprocesses. Every secret here is a FAKE file
under a tmp dir; the real ~/.ssh and the real data dir are never touched."""

import os
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.conftest import init_repo, run_git
from tests.waiting import until

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")

SECRET = "FAKE-SECRET-VALUE-4711"


class World:
    """A fake operator home with a fake data dir and fake credentials, and a task worktree."""

    def __init__(self, root: Path, data_inside_worktree: bool):
        self.home = root / "home"
        self.home.mkdir()
        self.repo = init_repo(self.home / "proj")
        self.wt = self.home / "proj" / ".worktrees" / "T-1"
        run_git(self.repo, "worktree", "add", "-q", "-b", "task/T-1", str(self.wt), "main")
        self.data = (self.wt / ".data") if data_inside_worktree else (self.home / ".moshpit")
        (self.data / "forge").mkdir(parents=True)
        for rel in ("moshpit.db", "mcp.token", "forge/x.token", "read-programs.json"):
            (self.data / rel).write_text(SECRET)
        self.ssh = self.home / ".ssh" / "id_x"
        self.gh = self.home / ".config" / "gh" / "hosts.yml"
        self.glab = self.home / ".config" / "glab-cli" / "config.yml"
        self.push_key = root / "keys" / "push.key"
        for f in (self.ssh, self.gh, self.glab, self.push_key):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(SECRET)
        (self.data / "integrations.yaml").write_text(f"proj:\n  push:\n    remote: git@example.invalid:o/r.git\n"
                                                     f"    key: {self.push_key}\n")
        self.secrets = [self.data / "moshpit.db", self.data / "mcp.token",
                        self.data / "forge" / "x.token", self.data / "read-programs.json", self.ssh, self.gh,
                        self.glab, self.push_key]

    def run(self, cmd, **kw):
        kw.setdefault("timeout", 60)
        return sandbox.run_project_command(["sh", "-c", cmd] if isinstance(cmd, str) else cmd, kind=kw.pop("kind", "test"), cwd=self.wt, data_dir=self.data,
                                           repo=self.repo, **kw)


@pytest.fixture(params=["data-in-home", "data-inside-worktree"])
def world(request, tmp_path, monkeypatch):
    w = World(tmp_path, request.param == "data-inside-worktree")
    monkeypatch.setenv("HOME", str(w.home))
    return w


def test_a_test_command_cannot_read_any_secret_file(world):
    lines = "; ".join(f'cat "{p}" 2>/dev/null && echo "LEAK {p.name}"' for p in world.secrets)
    r = world.run(f"{lines}; echo fine > ok.txt; cat ok.txt")
    assert SECRET not in r.output and "LEAK" not in r.output, r.output
    assert "fine" in r.output  # the sandbox itself works and the worktree is writable
    assert (world.wt / "ok.txt").read_text().strip() == "fine"


def test_a_test_command_cannot_list_the_hidden_dirs(world):
    r = world.run(f"ls -A '{world.home}/.ssh' '{world.home}/.config' '{world.data}' 2>&1; true")
    assert "id_x" not in r.output and "mcp.token" not in r.output and "hosts.yml" not in r.output, r.output


@pytest.mark.parametrize("address", ["127.0.0.1", "127.0.0.2"])  # moshpit can listen on two addresses
def test_a_test_command_cannot_reach_an_address_of_the_host(world, address):
    srv = socket.socket()
    srv.bind((address, 0))
    srv.listen(5)
    srv.settimeout(0.5)
    port = srv.getsockname()[1]
    code = (f"import socket\ntry:\n s=socket.create_connection(('{address}',{port}),timeout=3);print('CONNECTED')\n"
            "except OSError as e:\n print('REFUSED', type(e).__name__)")
    r = world.run(f"python3 -c \"{code}\" 2>&1; true")
    assert "CONNECTED" not in r.output and "REFUSED" in r.output, r.output  # python ran, the connect failed
    with pytest.raises(socket.timeout):
        srv.accept()
    srv.close()


def test_a_test_command_cannot_read_moshpits_proc_environ(world):
    r = world.run(f"cat /proc/{os.getpid()}/environ 2>&1 | head -c 200; test -r /proc/{os.getpid()}/environ && echo READABLE; true")
    assert "READABLE" not in r.output, r.output
    assert "HOME=" not in r.output and "cat:" in r.output  # cat ran and failed


def test_the_env_is_default_deny_and_holds_no_fake_credential(world, monkeypatch):
    fakes = {"SSH_AUTH_SOCK": "/fake/agent.sock", "GH_TOKEN": SECRET, "GITHUB_TOKEN": SECRET, "GITLAB_TOKEN": SECRET,
             "MOSHPIT_FORGE_X": SECRET, "MOSHPIT_MCP_TOKEN": SECRET, "ANTHROPIC_API_KEY": SECRET,
             "AWS_SECRET_ACCESS_KEY": SECRET, "GIT_ASKPASS": "/fake/askpass", "MY_PASSWORD": SECRET}
    for k, v in fakes.items():
        monkeypatch.setenv(k, v)
    r = world.run("env")
    assert SECRET not in r.output and "/fake/" not in r.output, r.output
    names = {line.split("=", 1)[0] for line in r.stdout.splitlines() if "=" in line}
    assert not names & set(fakes)
    assert {"PATH", "HOME", "TMPDIR"} <= names
    assert names <= {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "VIRTUAL_ENV", "UV_CACHE_DIR", "XDG_CACHE_HOME",
                     "XDG_CONFIG_HOME", "XDG_DATA_HOME", "PWD", "SHLVL", "_", "OLDPWD"}, names


def test_extra_env_names_are_checked_for_secret_looking_names(world):
    with pytest.raises(ValueError):
        world.run("env", env={"GH_TOKEN": "x"})
    assert "MOSHPIT_ITEM=I-1" in world.run("env", env={"MOSHPIT_ITEM": "I-1"}).stdout


def test_filesystem_is_read_only_except_the_worktree_and_private_tmp_and_home(world):
    marker = Path("/tmp") / f"moshpit-host-marker-{os.getpid()}"
    marker.write_text("x")
    try:
        r = world.run(f"touch /usr/x 2>&1; echo $?; test -e {marker} && echo HOSTTMP; touch /tmp/a && echo tmp-ok; "
                      "touch $HOME/b && echo home-ok; ls -A $HOME")
        assert "HOSTTMP" not in r.output and "tmp-ok" in r.output and "home-ok" in r.output
        assert not (world.home / "b").exists() and not Path("/tmp/a").exists()
        assert r.stdout.splitlines()[0] != "0"
    finally:
        marker.unlink()


def test_the_main_checkout_is_not_visible_and_git_works_in_the_worktree(world):
    (world.wt / "new.txt").write_text("n")
    r = world.run(f"git status --porcelain; git log -1 --format=%s; ls '{world.repo}' 2>&1; cat '{world.repo}/README.md' 2>&1; true")
    assert "new.txt" in r.output and "init" in r.output, r.output
    assert "hello" not in r.output  # the main checkout's files are not bound


def test_pids_are_private(world):
    r = world.run("ls /proc | grep -c '^[0-9]'")
    assert int(r.stdout.strip()) < 20


def test_a_timeout_kills_the_whole_group_and_names_the_limit(world):
    marker = _sleep_marker()
    r = world.run(f"{marker} & {marker}", timeout=1)
    assert r.limit == "timeout" and "timed out after 1s" in r.reason and r.returncode is None
    until(lambda: not _alive(marker), "the sandboxed command to end", wait_s=10)


def test_an_output_cap_kills_the_command_and_names_the_limit(world):
    marker = _sleep_marker()
    r = world.run(f"yes | head -c 50000000; {marker}", max_output=20_000, timeout=60)
    assert r.limit == "output" and "output over 20000 bytes" in r.reason  # the cap, not the 60 s timeout, ended it
    assert len(r.stdout) <= 20_000
    until(lambda: not _alive(marker), "the sandboxed command to end", wait_s=10)


def test_no_sandboxed_process_outlives_moshpit(world):
    marker = _sleep_marker()
    code = ("import sys;from moshpit import sandbox;"
            "sandbox.run_project_command(sys.argv[2].split(), kind='test', cwd=sys.argv[1], timeout=120, repo=sys.argv[3])")
    p = subprocess.Popen([sys.executable, "-c", code, str(world.wt), marker, str(world.repo)], start_new_session=True)
    until(lambda: _alive(marker), "the sandboxed command started", wait_s=20)
    os.kill(p.pid, 9)  # moshpit dies without cleanup
    p.wait()
    try:
        until(lambda: not _alive(marker), "the sandboxed command is gone", wait_s=20)
    except AssertionError:
        pass  # the assert below prints the process table
    assert not _alive(marker), subprocess.run(["ps", "-eo", "pid,ppid,pgid,sid,stat,args"], capture_output=True,
                                              text=True).stdout[-3000:]


def test_a_mobile_style_run_shares_one_private_loopback(world):
    """Two processes of one run reach each other on 127.0.0.1, the host does not reach them."""
    from moshpit.flow import mobilecheck
    port = mobilecheck._free_port()  # a free port at run time: a moshpit on the machine may hold the default one
    server = f"import http.server,socketserver;socketserver.TCPServer(('127.0.0.1',{port}),http.server.SimpleHTTPRequestHandler).serve_forever()"
    client = f"import urllib.request,time\nfor _ in range(50):\n try:\n  print(urllib.request.urlopen('http://127.0.0.1:{port}/',timeout=1).status);break\n except Exception:\n  time.sleep(0.1)"
    r = world.run(f"python3 -c \"{server}\" & python3 -c \"{client}\"; kill %1", kind="mobile")
    assert r.stdout.strip().endswith("200"), r.output
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_the_real_mobile_check_runs_app_and_browser_in_sandboxes(world):
    from moshpit.flow import mobilecheck
    from moshpit.flow.render import find_chrome
    if not find_chrome():
        pytest.skip("no Chrome here")
    (world.wt / "good.html").write_text(
        '<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        "<body><p>Hello there</p></body></html>")
    spec = {"start": ["python3", "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
            "config": {"url": "http://127.0.0.1:{port}/", "paths": ["/good.html"]},
            "viewports": ["phone"], "warnings": []}
    r = mobilecheck.run_project(spec, world.wt, repo=world.repo, timeout=120)
    assert r["status"] in ("pass", "fail", "skipped"), r
    assert not r.get("start_failed"), r  # the app started and answered inside the sandbox
    assert r["status"] != "skipped", r  # and the browser started inside it too


def test_no_env_var_of_moshpit_adds_a_bind(world, tmp_path, monkeypatch):
    """Binds come only from the call sites' own parameters: config in the environment must not re-expose a path."""
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "f.txt").write_text(SECRET)
    for name in ("MOSHPIT_SANDBOX_RO", "MOSHPIT_SANDBOX_RW", "MOSHPIT_SANDBOX_BINDS"):
        monkeypatch.setenv(name, f"{extra}:{world.data}:{world.home / '.ssh'}")
    r = world.run(f"cat '{extra}/f.txt' '{world.data}/mcp.token' '{world.ssh}' 2>&1; true")
    assert SECRET not in r.output, r.output


def _path_in_sandbox(world):
    return world.run("echo $PATH").stdout.strip().split(":")


def test_relative_and_empty_path_entries_are_not_bound(world, tmp_path, monkeypatch):
    here = tmp_path / "cwd"
    (here / "evil").mkdir(parents=True)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", f"evil::.:./evil:bin:{os.environ['PATH']}")
    path = _path_in_sandbox(world)
    assert not {"", ".", "evil", "./evil", "bin"} & set(path), path
    assert "/usr/bin" in path


def test_a_path_dir_that_links_into_a_hidden_dir_is_not_bound(world, monkeypatch):
    link = world.home / "linkbin"
    link.symlink_to(world.data)
    link2 = world.home / "sshbin"
    link2.symlink_to(world.home / ".ssh")
    monkeypatch.setenv("PATH", f"{link}:{link2}:{os.environ['PATH']}")
    path = _path_in_sandbox(world)
    assert str(link) not in path and str(link2) not in path, path
    r = world.run(f"cat '{link}/mcp.token' '{link2}/id_x' 2>&1; true")
    assert SECRET not in r.output, r.output


def test_a_path_dir_under_the_main_checkout_is_not_bound(world, monkeypatch):
    tools = world.repo / "tools"
    tools.mkdir()
    (tools / "x").write_text(SECRET)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    assert str(tools) not in _path_in_sandbox(world)
    assert SECRET not in world.run(f"cat '{tools}/x' 2>&1; true").output


def test_a_secret_inside_the_main_git_dir_is_still_hidden(world):
    """The main .git is bound read-only for git. If a data dir or key sat inside it, it is masked like any other."""
    inside = world.repo / ".git" / "moshpit-data"
    inside.mkdir()
    (inside / "mcp.token").write_text(SECRET)
    (world.repo / ".git" / "push.key").write_text(SECRET)
    sandbox.protect(inside)
    try:
        r = sandbox.run_project_command(["sh", "-c", f"cat '{inside}/mcp.token' '{world.repo}/.git/push.key' 2>&1; "
                                         "git log -1 --format=%s"], kind="test", cwd=world.wt, timeout=30, data_dir=inside, repo=world.repo,
                                        hide=[world.repo / ".git" / "push.key"])
    finally:
        sandbox._protected.remove(inside.resolve())
    assert SECRET not in r.output and "init" in r.output, r.output


def test_the_app_registers_its_data_dir_as_hidden(tmp_path, monkeypatch):
    from moshpit.api import create_app
    monkeypatch.setattr(sandbox, "_protected", [])
    create_app(tmp_path / "appdata" / "moshpit.db")
    assert (tmp_path / "appdata").resolve() in sandbox._protected


def test_without_bwrap_no_project_command_runs(world, monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda *a, **k: None)
    r = world.run("echo ran > ran.txt")
    assert r.limit == "unavailable" and "bubblewrap" in r.reason and r.returncode is None
    assert not (world.wt / "ran.txt").exists()


def _sleep_marker() -> str:
    """A long sleep with a command line of its own: _alive searches the whole machine, so no other run's may match."""
    return f"sleep 300.{secrets.randbelow(10**9):09d}"


def _alive(marker: str) -> bool:
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if marker in (d / "cmdline").read_bytes().decode(errors="ignore").replace("\0", " "):
                    return True
            except OSError:
                continue
    return False
