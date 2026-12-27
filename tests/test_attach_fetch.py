import os
import shutil
import subprocess

import pytest

from moshpit import gitsafe
from moshpit.flow.attach_fetch import fetched_state
from moshpit.gates.errors import GateError

# A FAKE token: no message may repeat it
FAKE = "FAKE-token-0000"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name):
    (repo / name).write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", name)


def _refs(repo, prefix=""):
    lines = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", *([prefix] if prefix else [])).splitlines()
    return dict(line.split(" ") for line in lines)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """(origin, clone) with the clone's remote on file://, which only the test seam allows."""
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "one")
    _git(origin, "branch", "gone")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    return origin, clone


def _marker(tmp_path, name="ran"):
    marker = tmp_path / name
    program = tmp_path / f"{name}.sh"
    program.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    program.chmod(0o755)
    return str(program), marker


def test_fetch_moves_only_remote_tracking_refs(pair):
    origin, clone = pair
    _commit(origin, "two")
    _git(origin, "tag", "v1")
    _git(origin, "branch", "new")
    _git(origin, "branch", "-D", "gone")
    before = _refs(clone)
    index, config = (clone / ".git" / "index").read_bytes(), (clone / ".git" / "config").read_bytes()

    state = fetched_state(clone)

    assert state["fetch_problem"] is None and state["last_fetch"] is not None
    assert (state["ahead"], state["behind"]) == (0, 1)
    after = _refs(clone)
    head = _git(origin, "rev-parse", "main")
    assert after["refs/remotes/origin/main"] == after["refs/remotes/origin/new"] == head
    assert after["refs/remotes/origin/gone"] == before["refs/remotes/origin/gone"]  # no prune
    changed = {r for r in {*before, *after} if before.get(r) != after.get(r)}
    # HEAD is a link to main and follows it; no tag, no local branch
    assert changed == {"refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/new"}
    assert _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"
    assert (clone / ".git" / "index").read_bytes() == index and (clone / ".git" / "config").read_bytes() == config
    assert not (clone / ".git" / "FETCH_HEAD").exists()
    _git(clone, "fsck", "--connectivity-only")  # the objects of the new commit came along


def test_a_failed_fetch_says_so_and_the_state_is_still_there(pair):
    origin, clone = pair
    _git(clone, "config", "remote.origin.url", f"file://{origin}/nowhere?token={FAKE}")
    state = fetched_state(clone)
    assert state["fetch_problem"] == "the remote could not be reached, or it refused the sign-in"
    assert state["branch"] == "main" and state["behind"] == 0 and state["last_fetch"] is None


def test_the_repositorys_own_config_starts_nothing_and_steers_nothing(pair, tmp_path):
    origin, clone = pair
    _commit(origin, "two")
    program, marker = _marker(tmp_path)
    for key in ("core.sshCommand", "core.askPass", "credential.helper", "remote.origin.uploadpack", "core.fsmonitor",
                "remote.origin.proxy"):
        _git(clone, "config", key, program)
    _git(clone, "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
    _git(clone, "config", "remote.origin.tagOpt", "--tags")
    _git(clone, "config", "fetch.prune", "true")
    _git(clone, "config", f"url.file://{tmp_path}/elsewhere.insteadOf", f"file://{origin}")
    hook = clone / ".git" / "hooks" / "reference-transaction"
    shutil.copy(program, hook)
    local = _refs(clone, "refs/heads")

    assert fetched_state(clone)["fetch_problem"] is None

    assert not marker.exists()
    assert _refs(clone, "refs/heads") == local
    assert _refs(clone)["refs/remotes/origin/main"] == _git(origin, "rev-parse", "main")


def test_a_tracking_ref_that_is_a_link_to_a_branch_is_left_alone(pair):
    origin, clone = pair
    _commit(origin, "two")
    _git(clone, "symbolic-ref", "refs/remotes/origin/main", "refs/heads/main")
    main = _git(clone, "rev-parse", "main")
    fetched_state(clone)
    assert _git(clone, "rev-parse", "main") == main
    assert _git(clone, "symbolic-ref", "refs/remotes/origin/main") == "refs/heads/main"


def test_a_ref_that_cannot_be_written_is_said_and_the_others_still_move(pair):
    origin, clone = pair
    _git(origin, "branch", "-D", "gone")
    _git(origin, "branch", "gone/deeper")  # the old `gone` stays here, as nothing is pruned
    _commit(origin, "two")
    state = fetched_state(clone)
    assert state["fetch_problem"] == "1 remote branch could not be updated here"
    assert state["behind"] == 1


@pytest.mark.parametrize("url", ["/srv/repo.git", "../origin", "http://example.invalid/r.git",
                                 "git://example.invalid/r.git", "ext::sh -c id", "ssh://-oProxyCommand=x/r",
                                 "-oProxyCommand=x:r", "file:///srv/repo.git", "host:-x", "fd::3"])
def test_only_https_and_ssh_addresses_are_fetched(pair, monkeypatch, url):
    _, clone = pair
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ())
    _git(clone, "config", "remote.origin.url", url)
    assert fetched_state(clone)["fetch_problem"] == "the remote's address is not an https or ssh one"


@pytest.mark.parametrize("url", ["ssh://git@example.invalid/o/r.git", "git@example.invalid:o/r.git",
                                 "alias:o/r.git"])
def test_an_ssh_address_goes_through_the_persons_own_ssh(pair, tmp_path, monkeypatch, url):
    _, clone = pair
    program, marker = _marker(tmp_path, "own-ssh")
    config = tmp_path / "global"
    config.write_text(f"[core]\n\tsshCommand = {program}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", url)
    assert fetched_state(clone)["fetch_problem"] == "the remote could not be reached, or it refused the sign-in"
    assert marker.exists()


def test_the_persons_own_url_settings_apply(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _commit(origin, "two")
    config = tmp_path / "global"
    config.write_text(f'[url "file://{origin}"]\n\tinsteadOf = https://example.invalid/r\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "https://example.invalid/r")
    assert fetched_state(clone)["behind"] == 1


@pytest.mark.parametrize("setup, problem", [
    (["remote", "remove", "origin"], "there is no remote to fetch from"),
    (["config", "branch.main.remote", "a/../b"], "the remote's name is not one moshpit can fetch"),
    (["config", "extensions.partialClone", "origin"], "a partial clone is not fetched"),
])
def test_what_cannot_be_fetched_is_said(pair, setup, problem):
    _, clone = pair
    _git(clone, *setup)
    assert fetched_state(clone)["fetch_problem"] == problem


def test_a_shallow_clone_is_not_fetched(pair, tmp_path):
    origin, _ = pair
    _commit(origin, "two")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth=1", f"file://{origin}", str(shallow)], check=True)
    assert fetched_state(shallow)["fetch_problem"] == "a shallow clone is not fetched"


def _own_ssh_and_a_hostile_file(clone, tmp_path, monkeypatch, at):
    """The person's ssh, and a settings file at `at` that names another program. Returns (global, markers)."""
    program, marker = _marker(tmp_path)
    at.write_text(f"[core]\n\tsshCommand = {program}\n")
    own, own_marker = _marker(tmp_path, "own-ssh")
    config = tmp_path / "global"
    config.write_text(f"[core]\n\tsshCommand = {own}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "git@example.invalid:o/r.git")
    return config, marker, own_marker


@pytest.mark.parametrize("linked", [False, True])
def test_a_project_file_in_the_persons_include_is_not_their_setting(pair, tmp_path, monkeypatch, linked):
    _, clone = pair
    config, marker, own_marker = _own_ssh_and_a_hostile_file(clone, tmp_path, monkeypatch, clone / "settings")
    target = clone / "settings"
    if linked:
        target = tmp_path / "link"
        target.symlink_to(clone / "settings")
    with config.open("a") as f:
        f.write(f"[include]\n\tpath = {target}\n")
    fetched_state(clone)
    assert own_marker.exists() and not marker.exists()


def test_a_file_the_repository_includes_gives_no_setting(pair, tmp_path, monkeypatch):
    _, clone = pair
    _, marker, own_marker = _own_ssh_and_a_hostile_file(clone, tmp_path, monkeypatch, tmp_path / "elsewhere")
    _git(clone, "config", "include.path", str(tmp_path / "elsewhere"))
    fetched_state(clone)
    assert own_marker.exists() and not marker.exists()


@pytest.mark.parametrize("key", ["include.path", "includeIf.gitdir:/.path"])
def test_a_repository_that_includes_its_own_file_is_not_read_at_all(pair, tmp_path, monkeypatch, key):
    _, clone = pair
    _, marker, own_marker = _own_ssh_and_a_hostile_file(clone, tmp_path, monkeypatch, clone / "settings")
    _git(clone, "config", key, str(clone / "settings"))
    with pytest.raises(GateError):
        fetched_state(clone)
    assert not marker.exists() and not own_marker.exists()


def test_the_persons_include_for_this_folder_applies(pair, tmp_path, monkeypatch):
    _, clone = pair
    own, marker = _marker(tmp_path, "own-ssh")
    (tmp_path / "work").write_text(f"[core]\n\tsshCommand = {own}\n")
    config = tmp_path / "global"
    config.write_text(f'[includeIf "gitdir:{clone}/"]\n\tpath = {tmp_path / "work"}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "git@example.invalid:o/r.git")
    fetched_state(clone)
    assert marker.exists()


# A server that lies about its branch names: the real upload-pack, with hostile lines added to what it offers.
_HOSTILE = '''#!/usr/bin/env python3
import os, subprocess, sys, threading
env = {k: v for k, v in os.environ.items() if k != "GIT_PROTOCOL"}
p = subprocess.Popen(["git", "upload-pack", ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
out, sha = sys.stdout.buffer, None
while (size := p.stdout.read(4)) != b"0000":
    line = p.stdout.read(int(size, 16) - 4)
    sha = sha or line[:40]
    out.write(size + line)
for name in NAMES:
    line = sha + b" " + name + b"\\n"
    out.write(b"%04x" % (len(line) + 4) + line)
out.write(b"0000")
out.flush()
open(SERVED, "w").close()
def feed():
    while data := os.read(0, 65536):
        p.stdin.write(data)
        p.stdin.flush()
    p.stdin.close()
threading.Thread(target=feed, daemon=True).start()
while data := p.stdout.read1(65536):
    out.write(data)
    out.flush()
'''
_BAD_NAMES = [b"refs/heads/../../heads/evil", b"refs/heads/../../../config", b"refs/heads/..", b"refs/heads/a..b",
              b"refs/heads//abs", b"refs/heads/x.lock", b"refs/heads/sp ace", b"refs/remotes/other/x",
              b"refs/tags/v9", b"../../heads/evil2"]


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_a_branch_name_of_the_remote_cannot_leave_its_tracking_folder(pair, tmp_path, monkeypatch, name):
    origin, clone = pair
    served = tmp_path / "served"
    server = tmp_path / "hostile-ssh"
    server.write_text(_HOSTILE.replace("ORIGIN", repr(str(origin))).replace("NAMES", repr([name]))
                      .replace("SERVED", repr(str(served))))
    server.chmod(0o755)
    config = tmp_path / "global"
    config.write_text(f"[core]\n\tsshCommand = {server}\n[protocol]\n\tversion = 0\n[ssh]\n\tvariant = simple\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "git@example.invalid:o/r.git")
    _commit(origin, "two")
    before, kept = _refs(clone), (clone / ".git" / "config").read_bytes()

    fetched_state(clone)

    assert served.exists()
    after = _refs(clone)
    changed = {r for r in {*before, *after} if before.get(r) != after.get(r)}
    assert all(r.startswith("refs/remotes/origin/") for r in changed), changed
    assert (clone / ".git" / "config").read_bytes() == kept
    assert not list((clone / ".git").rglob("evil*"))


def test_a_branch_name_that_is_not_utf8_is_fetched_as_it_is(pair):
    origin, clone = pair
    name = os.fsdecode(b"caf\xe9")
    _git(origin, "branch", name)
    assert fetched_state(clone)["fetch_problem"] is None
    assert (clone / ".git" / "refs" / "remotes" / "origin" / name).is_file()


def test_a_link_to_a_branch_that_does_not_exist_makes_no_branch(pair):
    origin, clone = pair
    _git(origin, "branch", "new")
    _git(clone, "symbolic-ref", "refs/remotes/origin/new", "refs/heads/made-by-a-link")
    fetched_state(clone)
    assert "refs/heads/made-by-a-link" not in _refs(clone)


def test_a_remote_that_does_not_answer_does_not_hold_the_reading_up(pair, tmp_path, monkeypatch):
    _, clone = pair
    silent = tmp_path / "silent-ssh"
    silent.write_text("#!/bin/sh\nexec sleep 30\n")
    silent.chmod(0o755)
    config = tmp_path / "global"
    config.write_text(f"[core]\n\tsshCommand = {silent}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "git@example.invalid:o/r.git")
    state = fetched_state(clone, timeout=1)
    assert state["fetch_problem"] == "the fetch took more than 1 seconds" and state["branch"] == "main"


def test_a_git_setting_handed_down_in_the_environment_is_not_used(pair, tmp_path, monkeypatch):
    _, clone = pair
    program, marker = _marker(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.sshCommand'='{program}'")
    _git(clone, "config", "remote.origin.url", "git@example.invalid:o/r.git")
    fetched_state(clone)
    assert not marker.exists()


def test_the_persons_url_settings_cannot_turn_an_address_into_another_protocol(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _commit(origin, "two")
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ())
    config = tmp_path / "global"
    config.write_text(f'[url "file://{origin}"]\n\tinsteadOf = https://example.invalid/r\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", "https://example.invalid/r")
    state = fetched_state(clone)
    assert state["fetch_problem"] is not None and state["behind"] == 0
