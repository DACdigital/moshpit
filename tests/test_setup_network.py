"""The setup command reaches listed hosts and nothing else; the commands after it have no network. Real bubblewrap. No
test leaves the computer: a listed address from a documentation range is let through and then cannot be reached (502)."""

import json
import tempfile

import pytest

from moshpit import sandbox
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.test_netguard import ELSEWHERE

# Run inside the sandbox: what each way out answers, and what the command can see.
PROBE = """
import json, os, socket, sys, urllib.parse
out = {"env": sorted(k for k in os.environ if "proxy" in k.lower() or "TOKEN" in k)}
proxy = urllib.parse.urlsplit(os.environ.get("HTTPS_PROXY", ""))
for target in sys.argv[1:]:
    try:
        with socket.create_connection((proxy.hostname or "127.0.0.1", proxy.port or 9), 20) as c:
            c.sendall(f"CONNECT {target} HTTP/1.1\\r\\n\\r\\n".encode())
            out[target] = c.recv(100).split()[1].decode()
    except OSError:
        out[target] = "no proxy"
try:
    socket.create_connection(("192.0.2.10", 443), 3).close()
    out["direct"] = "open"
except OSError:
    out["direct"] = "closed"
print(json.dumps(out))
"""
TARGETS = [f"{ELSEWHERE}:443", "192.0.2.77:443", "127.0.0.1:443"]


def probe(cwd, kind="setup", **kw):
    r = sandbox.run_project_command(["/usr/bin/python3", "-I", "-c", PROBE, *TARGETS], kind=kind, cwd=cwd, timeout=60,
                                    **kw)
    assert r.returncode == 0, r.reason or r.output
    return json.loads(r.stdout)


def test_setup_reaches_only_listed_hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://host-proxy.invalid:1")
    monkeypatch.setenv("MY_TOKEN", "fake")
    said = probe(tmp_path, network="user", hosts=(ELSEWHERE, "127.0.0.1"))
    assert [said[t] for t in TARGETS] == ["502", "403", "403"]
    assert said["direct"] == "closed" and "MY_TOKEN" not in said["env"]


def test_the_command_after_setup_has_no_proxy_and_no_network(tmp_path):
    probe(tmp_path, network="user", hosts=(ELSEWHERE,))
    said = probe(tmp_path, kind="test")
    assert said["env"] == [] and said["direct"] == "closed" and {said[t] for t in TARGETS} == {"no proxy"}


def test_setup_keeps_the_exit_code_and_output_of_the_command(tmp_path):
    r = sandbox.run_project_command(["sh", "-c", "echo out; echo err >&2; exit 7"], kind="setup", cwd=tmp_path,
                                    timeout=60, network="user")
    assert (r.returncode, r.stdout, r.stderr) == (7, "out\n", "err\n")


def test_without_the_proxy_no_setup_runs(tmp_path, monkeypatch):
    deep = tmp_path / ("d" * 200)  # too long for the path of a unix socket
    deep.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(deep))
    r = sandbox.run_project_command(["touch", "ran.txt"], kind="setup", cwd=tmp_path, timeout=20, network="user")
    assert r.limit == "unavailable" and "proxy" in r.reason and str(tmp_path) not in r.reason
    assert not (tmp_path / "ran.txt").exists()


def test_a_task_folder_is_made_with_its_setup_and_its_hosts(repo):
    setup = ["/usr/bin/python3", "-I", "-c", PROBE, *TARGETS]
    script = ["sh", "-c", '"$@" > said.json', "sh", *setup]
    made = WorktreeManager(repo, setup=script, hosts=(ELSEWHERE,)).create("T-1")
    said = json.loads((made.path / "said.json").read_text())
    assert [said[t] for t in TARGETS] == ["502", "403", "403"]


def test_a_failed_setup_says_what_setup_cannot_do_yet(repo):
    with pytest.raises(WorktreeError, match="git dependencies do not work yet"):
        WorktreeManager(repo, setup=["false"]).create("T-1")


def test_package_installs_still_have_no_network(tmp_path):
    r = sandbox.run_project_command(["touch", "ran.txt"], kind="deps", cwd=tmp_path, timeout=20, network="user")
    assert r.limit == "unavailable" and r.reason == sandbox.NO_NETWORK
    assert not (tmp_path / "ran.txt").exists()
