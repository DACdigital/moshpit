"""A push offers the configured deploy key and nothing else, or it does not run.

git runs a fake ssh that only records its arguments (no network). The real ssh is then asked with `-G` what it takes
from them: `-G` prints the options and opens no key. `-F /dev/null` goes first, so no user config is read. The real
~/.ssh is never a test input: ssh takes `~` from the passwd entry, so a scratch HOME would not move it."""

import os
import shlex
import subprocess

import pytest

from moshpit import gitsafe
from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import env  # noqa: F401  (fixture)

REMOTE = "ssh://nobody@fake.invalid/r.git"
HOST_REASON = ("the forge host key is not confirmed: a person must compare its fingerprint with the one the forge "
               "publishes and confirm it; moshpit never trusts a host by itself")


@pytest.fixture
def sx(env, tmp_path, monkeypatch):  # noqa: F811
    """The push env with an ssh remote and a recording ssh, on PATH and at the runner's test seam."""
    bin_dir, log = tmp_path / "bin", tmp_path / "ssh.log"
    bin_dir.mkdir()
    fake = bin_dir / "ssh"  # named ssh: git then does not probe it with -G
    fake.write_text(f"#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> '{log}'\necho END >> '{log}'\nexit 255\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(gitsafe, "SSH", str(fake))
    run_git(env.repo, "remote", "set-url", "origin", REMOTE)
    run_git(env.repo, "branch", "task/T-1")

    def calls():
        if not log.exists():
            return []
        return [c.splitlines() for c in log.read_text().split("END\n") if c]
    env.calls = calls
    env.use = lambda key: env.configure(remote=REMOTE, key=str(key), branches=["main", "task/*"])
    return env


def main_push(sx):
    return sx.run(sx.commit())


def task_push(sx):
    return push.push_task_branch(sx.conn, sx.project, "T-1")


def delete(sx):
    return push.delete_remote_branch(sx.conn, sx.project, "task/T-1", actor_type="human", actor_id="m")


NETWORK = {"main-push": main_push, "task-push": task_push, "branch-delete": delete}


def options(words):
    """The words git gave ssh, up to the host."""
    return words[:next(i for i, w in enumerate(words) if w.endswith("fake.invalid"))]


def real_ssh(words, *extra):
    r = subprocess.run(["/usr/bin/ssh", "-F", "/dev/null", *extra, *options(words), "nobody@fake.invalid"],
                       capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "SHELL": "/bin/sh"}, timeout=30)
    return r.stdout + r.stderr


def real_key(folder):
    folder.mkdir()
    key = folder / "push.key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "fake", "-f", str(key)], check=True)
    return key


ODD_DIRS = {"plain": "keys", "space": "a key's ~ dir", "percent": "p%h%%d", "backslash": "b\\\\s\\t"}


@pytest.mark.parametrize("call", NETWORK.values(), ids=NETWORK.keys())
@pytest.mark.parametrize("name", ODD_DIRS.values(), ids=ODD_DIRS.keys())
def test_ssh_is_given_the_configured_key_and_nothing_of_the_users(sx, tmp_path, name, call):
    key = real_key(tmp_path / name)
    sx.use(key)
    call(sx)
    [words] = sx.calls()
    assert shlex.join(options(words)).startswith("-F /dev/null ")
    said = real_ssh(words, "-G").splitlines()
    as_option = str(key).replace("\\", "\\\\").replace("%", "%%")
    assert [line for line in said if line.startswith("identityfile ")] in (
        [f"identityfile {as_option}"], [f"identityfile {str(key).replace('%', '%%')}"])
    assert "identitiesonly yes" in said and "identityagent none" in said
    assert "globalknownhostsfile /dev/null" in said
    assert f"userknownhostsfile {sx.dir / 'known_hosts' / 'p'}" in said
    assert "stricthostkeychecking true" in said or "stricthostkeychecking yes" in said
    # the file ssh really opens after its own expansion: the configured one, and it was read
    taken = [line.split("identity file ", 1)[1].replace("\\\\", "\\")
             for line in real_ssh(words, "-v", "-o", "ProxyCommand=/bin/false").splitlines()
             if "identity file " in line and "-cert type " not in line]
    [(path, kind)] = [t.rsplit(" type ", 1) for t in taken]
    assert path == str(key) and kind != "-1"


@pytest.mark.parametrize("call", NETWORK.values(), ids=NETWORK.keys())
def test_a_key_under_the_home_folder_is_given_by_its_absolute_path(sx, tmp_path, monkeypatch, call):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    key = real_key(home / "keys")
    sx.use("~/keys/push.key")
    call(sx)
    [words] = sx.calls()
    assert options(words)[:2] == ["-F", "/dev/null"]
    assert [line for line in real_ssh(words, "-G").splitlines() if line.startswith("identityfile ")] == [
        f"identityfile {key}"]


def _missing(tmp_path):
    return tmp_path / "none" / "push.key"


def _folder(tmp_path):
    (tmp_path / "d.key").mkdir()
    return tmp_path / "d.key"


def _file(tmp_path, mode):
    key = tmp_path / "bad.key"
    key.write_text("FAKE")
    key.chmod(mode)
    return key


def _symlink(tmp_path):
    (tmp_path / "link.key").symlink_to(_file(tmp_path, 0o600))
    return tmp_path / "link.key"


def test_a_local_git_env_runs_no_ssh_and_takes_none_from_the_caller(monkeypatch):
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /FAKE/theirs")
    assert push._env({})["GIT_SSH_COMMAND"] == "/bin/false"


BAD_KEYS = {"missing": _missing, "directory": _folder, "unreadable": lambda t: _file(t, 0o000),
            "open-to-others": lambda t: _file(t, 0o644), "symlink": _symlink, "relative": lambda t: "keys/push.key",
            "unknown-user": lambda t: "~no-such-user-fake/k", "nul-in-user": lambda t: "~a\0b/k"}


@pytest.mark.parametrize("call", NETWORK.values(), ids=NETWORK.keys())
@pytest.mark.parametrize("make", BAD_KEYS.values(), ids=BAD_KEYS.keys())
def test_an_unusable_key_is_refused_before_ssh_starts(sx, tmp_path, make, call):
    sx.use(make(tmp_path))
    out = call(sx)
    assert out["outcome"] == "refused" and out["reason"] == gitsafe.KeyFileRefused.TEXT
    assert str(tmp_path) not in out["reason"]
    assert sx.calls() == []


@pytest.mark.parametrize("call", NETWORK.values(), ids=NETWORK.keys())
def test_a_key_path_ssh_cannot_take_is_refused_without_showing_it(sx, tmp_path, call):
    sx.use(real_key(tmp_path / "a${HOME}b"))
    out = call(sx)
    assert out["outcome"] == "refused" and out["reason"] == gitsafe.SshPathRefused.TEXT
    assert sx.calls() == []


@pytest.mark.parametrize("call", NETWORK.values(), ids=NETWORK.keys())
@pytest.mark.parametrize("state", ["missing", "open-to-others", "symlink", "folder-open-to-others", "folder-symlink"])
def test_an_unconfirmed_host_key_is_refused_and_never_trusted(sx, tmp_path, state, call):
    sx.use(real_key(tmp_path / "keys"))
    kh = sx.dir / "known_hosts" / "p"
    if state == "open-to-others":
        kh.chmod(0o644)
    elif state == "folder-open-to-others":
        kh.parent.chmod(0o777)
    elif state == "folder-symlink":
        kh.parent.rename(tmp_path / "moved")
        kh.parent.symlink_to(tmp_path / "moved")
    else:
        kh.unlink()
    if state == "symlink":
        (tmp_path / "theirs").write_text("")
        kh.symlink_to(tmp_path / "theirs")
    out = call(sx)
    assert out["outcome"] == "refused" and out["reason"] == HOST_REASON
    assert sx.calls() == []
    assert state != "missing" or not kh.exists()
