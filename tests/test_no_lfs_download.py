"""A git call of moshpit on the host downloads no LFS file: the env of every such call says so, and with a real git-lfs
a checkout or a merge leaves the pointer and asks no server."""

import hashlib
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from moshpit import gitsafe
from moshpit.flow import gitio
from moshpit.integrations import forge, push
from moshpit.privacy import git_env
from tests.conftest import run_git

VAR = "GIT_LFS_SKIP_SMUDGE"


def mirror_modes(tmp_path):
    return [gitsafe.fixed_env(mode, tmp_path, tmp_path, common_dir=tmp_path if mode == "agent" else None,
                              ssh_command="ssh" if mode == "remote" else None) for mode in gitsafe.MODES]


def push_call(repo, monkeypatch):
    seen = {}
    monkeypatch.setattr(push.subprocess, "run", lambda *a, **k: seen.update(k["env"]))
    push._git(repo, "status")
    return [seen]


@pytest.mark.parametrize("envs", [
    lambda repo, tmp, mp: [git_env(), git_env({VAR: "0"})],
    lambda repo, tmp, mp: [gitsafe.pinned(repo)[1]],
    lambda repo, tmp, mp: mirror_modes(tmp),
    lambda repo, tmp, mp: [push._env({})],
    lambda repo, tmp, mp: push_call(repo, mp),
    lambda repo, tmp, mp: [forge.tool_env(tool, "t", "h", "d") for tool in ("gh", "glab")],
], ids=["git_env", "pinned", "mirror modes", "push env", "push call", "forge tools"])
def test_every_env_of_a_host_git_call_downloads_no_lfs_file(repo, tmp_path, monkeypatch, envs):
    monkeypatch.setenv(VAR, "0")  # what moshpit inherited does not count
    assert {env.get(VAR) for env in envs(repo, tmp_path, monkeypatch)} == {"1"}


class Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    srv.requests = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def pointer(data: bytes) -> str:
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{hashlib.sha256(data).hexdigest()}\nsize {len(data)}\n"


@pytest.mark.skipif(not shutil.which("git-lfs"), reason="git-lfs is not installed")
@pytest.mark.parametrize("form", ["http", "ssh"])
def test_a_checkout_and_a_merge_download_no_lfs_file(repo, tmp_path, monkeypatch, server, form):
    log, ssh = tmp_path / "ssh.log", tmp_path / "ssh"
    ssh.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 1\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    monkeypatch.setenv(VAR, "0")
    address = (f"http://127.0.0.1:{server.server_port}/x.git/info/lfs" if form == "http"
               else "ssh://git@lfs.invalid/x.git")
    run_git(repo, "lfs", "install", "--local")
    (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (repo / "a.bin").write_bytes(b"here\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "lfs")
    there = pointer(b"not here\n")  # a branch with a pointer to a file this repo does not have, and an address for it
    base = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-qc", "task/T-1")
    (repo / ".lfsconfig").write_text(f"[lfs]\n\turl = {address}\n")
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin", "--no-filters"], input=there,
                          capture_output=True, text=True, check=True).stdout.strip()
    run_git(repo, "add", ".lfsconfig")
    run_git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},b.bin")
    run_git(repo, "commit", "-qm", "pointer")
    sha = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "reset", "-q", "--hard", base)  # no checkout of the branch by the test itself
    run_git(repo, "switch", "-q", "main")
    scratch = tmp_path / "scratch"

    assert gitsafe.run(repo, "worktree", "add", "--detach", str(scratch), sha).returncode == 0
    assert (scratch / "b.bin").read_text() == there
    (scratch / "b.bin").unlink()
    assert gitsafe.run(repo, "checkout", "--", "b.bin", cwd=scratch).returncode == 0
    merge = gitio.git(repo, "-c", "user.name=m", "-c", "user.email=m@localhost", "merge", "--no-ff", "-m", "m", sha,
                      check=False)
    assert merge.returncode == 0, merge.stderr
    assert server.requests == [] and not log.exists()
    assert (repo / "b.bin").read_text() == there and gitio.git(repo, "status", "--porcelain").stdout == ""
    # A later commit keeps the pointer as it is: it is not taken for a change, or stored as a pointer to a pointer.
    os.utime(repo / "b.bin", (0, 0))
    assert gitio.git(repo, "status", "--porcelain").stdout == ""
    (repo / "c.txt").write_text("c\n")
    assert gitio.commit_paths(repo, ["c.txt", "b.bin"], "c")
    assert run_git(repo, "rev-parse", "HEAD:b.bin") == blob
