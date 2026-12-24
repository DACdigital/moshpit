"""The hardened git runner (modes mirror, remote, agent): one fixed env, fixed -c options, a guard on the arguments a
caller may pass, a pinned ssh, a git version floor, and a check of the mirror before any host call. FAKE values only:
every program a test plants touches a marker file or is a stub."""

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe, sandbox

FAKE_PARENT_ENV = {
    "GIT_DIR": "/fake/other.git",
    "GIT_WORK_TREE": "/fake/tree",
    "GIT_CONFIG": "/fake/config",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.pager",
    "GIT_CONFIG_VALUE_0": "fake",
    "GIT_SSH_COMMAND": "/fake/ssh",
    "GIT_SSH": "/fake/ssh",
    "GIT_EXEC_PATH": "/fake/exec",
    "GIT_ASKPASS": "/fake/askpass",
    "GIT_PROXY_COMMAND": "/fake/proxy",
    "GIT_EXTERNAL_DIFF": "/fake/diff",
    "GIT_INDEX_FILE": "/fake/index",
    "GIT_OBJECT_DIRECTORY": "/fake/objects",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/fake/alt",
    "GIT_AUTHOR_NAME": "Fake Person",
    "GIT_TRACE": "/fake/trace",
    "SSH_AUTH_SOCK": "/fake/agent.sock",
    "http_proxy": "http://fake.invalid:3128",
    "HTTPS_PROXY": "http://fake.invalid:3128",
    "ALL_PROXY": "socks5://fake.invalid:1080",
    "GITHUB_TOKEN": "fake-token",
    "PATH": "/fake/bin:/usr/bin:/bin",
    "HOME": "/fake/home",
    "LD_PRELOAD": "/fake/lib.so",
}
FIXED_KEYS = {"PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
              "GIT_TERMINAL_PROMPT", "GIT_NO_REPLACE_OBJECTS", "GIT_NO_LAZY_FETCH", "GIT_DIR", "GIT_ATTR_SOURCE",
              "GIT_LFS_SKIP_SMUDGE",
              "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1"}
# what git itself adds to the env of a child it starts
GIT_ADDS = {"GIT_EXEC_PATH", "GIT_PREFIX", "GIT_CONFIG_PARAMETERS", "PWD", "OLDPWD", "SHLVL", "_"}


def make_mirror(tmp_path, name="p.git") -> Path:
    """A bare repo with one commit on main, in <tmp>/mirrors, both 0700, owned by this user."""
    mirrors = tmp_path / "mirrors"
    mirrors.mkdir(mode=0o700)
    mirrors.chmod(0o700)
    m = mirrors / name
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": "/dev/null"}
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(m)], check=True, env=env)
    tree = subprocess.run(["git", "-C", str(m), "mktree"], input="", capture_output=True, text=True, check=True,
                          env=env).stdout.strip()
    c = subprocess.run(["git", "-C", str(m), *ident, "commit-tree", tree, "-m", "init"], capture_output=True,
                       text=True, check=True, env=env).stdout.strip()
    subprocess.run(["git", "-C", str(m), "update-ref", "refs/heads/main", c], check=True, env=env)
    m.chmod(0o700)
    return m


@pytest.fixture
def mirror(tmp_path):
    return make_mirror(tmp_path)


@pytest.fixture
def scratch(tmp_path):
    d = tmp_path / "scratch"
    d.mkdir(mode=0o700)
    return d


REAL_VERSION_TEXT = []  # the runner's own version probe, kept before the fixture replaces it


@pytest.fixture(autouse=True)
def _fresh_version_check(monkeypatch):
    """A new process each time, and a git that is new enough (a test that wants another says so)."""
    REAL_VERSION_TEXT[:] = [getattr(gitsafe, "_git_version_text", None)]
    monkeypatch.setattr(gitsafe, "_version_ok", None, raising=False)
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.43.0", raising=False)


def test_the_real_git_here_is_new_enough():
    assert gitsafe.check_git_version(REAL_VERSION_TEXT[0]()) >= (2, 40)


# ---------------------------------------------------------------- the fixed env


@pytest.mark.parametrize("mode", ["mirror", "remote", "agent"])
def test_env_is_exactly_the_fixed_set(mode, tmp_path, scratch, monkeypatch):
    for k, v in FAKE_PARENT_ENV.items():
        monkeypatch.setenv(k, v)
    env = gitsafe.fixed_env(mode, tmp_path / "g.git", scratch,
                            common_dir=tmp_path / "c.git" if mode == "agent" else None,
                            ssh_command="/usr/bin/ssh -F /dev/null" if mode == "remote" else None)
    expect = set(FIXED_KEYS)
    if mode == "agent":
        expect = (expect - {"GIT_ATTR_SOURCE"}) | {"GIT_COMMON_DIR"}
    if mode == "remote":
        expect |= {"GIT_SSH_COMMAND"}
    assert set(env) == expect
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["LANG"] == "C.UTF-8" and env["LC_ALL"] == "C"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_DIR"] == str(tmp_path / "g.git")
    assert env["HOME"] == str(scratch) and env["TMPDIR"] == str(scratch)
    assert not any("/fake/" in v or "fake" in v.lower() for v in env.values())
    assert not any(k.startswith("GIT_") and k not in FIXED_KEYS | {"GIT_COMMON_DIR", "GIT_SSH_COMMAND"} for k in env)


def test_attr_source_is_the_empty_tree_on_the_host_only(tmp_path, scratch):
    assert gitsafe.fixed_env("mirror", tmp_path, scratch)["GIT_ATTR_SOURCE"] == gitsafe.EMPTY_TREE
    assert gitsafe.fixed_env("remote", tmp_path, scratch,
                             ssh_command="x")["GIT_ATTR_SOURCE"] == gitsafe.EMPTY_TREE
    assert "GIT_ATTR_SOURCE" not in gitsafe.fixed_env("agent", tmp_path, scratch, common_dir=tmp_path)


def test_a_ssh_command_only_in_remote_mode(tmp_path, scratch):
    with pytest.raises(ValueError):
        gitsafe.fixed_env("mirror", tmp_path, scratch, ssh_command="/usr/bin/ssh")
    with pytest.raises(ValueError):
        gitsafe.fixed_env("remote", tmp_path, scratch)
    with pytest.raises(ValueError):
        gitsafe.fixed_env("bogus", tmp_path, scratch)


def test_a_real_child_gets_no_parent_variable(mirror, scratch, tmp_path, monkeypatch):
    """git starts the fake ssh as its child (the one program a call may reach): what that child prints with `env` is
    what every child of the runner sees."""
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    for k, v in FAKE_PARENT_ENV.items():
        monkeypatch.setenv(k, v)
    gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=_key(tmp_path),
                       known_hosts=_known_hosts(tmp_path), scratch=scratch)
    text = log.read_text()
    seen = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("ARG:"))
    allowed = FIXED_KEYS | GIT_ADDS | {"GIT_SSH_COMMAND", "GIT_PROTOCOL"}
    assert set(seen) <= allowed, set(seen) - allowed
    assert seen["PATH"].endswith("/usr/bin:/bin") and "/fake" not in seen["PATH"]  # git adds its own exec dir first
    assert seen["HOME"] == str(scratch) and seen["TMPDIR"] == str(scratch)
    assert not any(v in text for v in ("/fake/", "fake-token", "fake.invalid:3128", "Fake Person"))


# ---------------------------------------------------------------- the fixed -c options

REQUIRED_C = ["core.fsmonitor=", "core.hooksPath=/dev/null", "gc.auto=0", "maintenance.auto=false",
              "core.pager=cat", "credential.helper=", "protocol.allow=never"]


def _pairs(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]


@pytest.mark.parametrize("opt", REQUIRED_C)
def test_every_fixed_option_is_present(opt):
    assert opt in _pairs(gitsafe.fixed_options())


def test_attributes_file_is_off_too():
    assert "core.attributesFile=/dev/null" in _pairs(gitsafe.fixed_options())


def test_only_the_named_protocol_is_allowed_after_the_deny():
    opts = _pairs(gitsafe.fixed_options(("ssh",)))
    assert opts.index("protocol.allow=never") < opts.index("protocol.ssh.allow=always")
    assert "protocol.file.allow=always" not in opts
    with pytest.raises(ValueError):
        gitsafe.fixed_options(("ext",))


def test_the_built_argv_carries_the_options_for_each_host_mode(mirror, scratch, monkeypatch):
    seen = []
    real = sandbox.run_host_group
    monkeypatch.setattr(sandbox, "run_host_group", lambda argv, **kw: (seen.append((argv, kw)), real(argv, **kw))[1])
    gitsafe.run_mirror(mirror, "rev-parse", "--verify", refs=["refs/heads/main"], scratch=scratch)
    argv, kw = seen[-1]
    assert argv[0] == "git"
    for opt in REQUIRED_C:
        assert opt in _pairs(argv)
    assert kw["env"]["GIT_DIR"] == str(mirror)
    assert Path(kw["cwd"]) == scratch and kw["input_data"] is None


def _capture_argv(monkeypatch) -> list:
    """Every argv the runner hands to the host spawn (nothing starts)."""
    seen: list = []
    monkeypatch.setattr(sandbox, "run_host_group", lambda argv, **kw: (seen.append(list(argv)), sandbox.RunResult(0))[1])
    return seen


@pytest.mark.parametrize("sub", ["diff", "log", "show", "diff-tree"])
def test_diff_log_show_always_get_no_textconv_no_ext_diff(sub, mirror, scratch, monkeypatch):
    seen = _capture_argv(monkeypatch)
    gitsafe.run_mirror(mirror, sub, refs=["main"], scratch=scratch)
    i = seen[-1].index(sub)
    assert seen[-1][i + 1:i + 3] == ["--no-textconv", "--no-ext-diff"]


# ---------------------------------------------------------------- the arg guard

# The allow list itself (every refused spelling, every allowed call) is tests/test_gitsafe_allow.py. Here: each run_*
# function applies it before it starts anything.

REFUSED = [
    ["clone", "-u", "/fake/prog", "/a", "/b"],
    ["fetch", "--upload-pack=/fake/prog"],
    ["log", "-c", "core.sshCommand=evil"],
    ["log", "--output=/fake/out"],
    ["config", "core.pager", "/fake/prog"],
]


@pytest.mark.parametrize("args", REFUSED, ids=[" ".join(a) for a in REFUSED])
def test_every_mode_applies_the_guard_before_starting_anything(args, mirror, scratch, monkeypatch):
    monkeypatch.setattr(gitsafe.subprocess, "run", lambda *a, **k: pytest.fail("git was started"))
    monkeypatch.setattr(gitsafe.subprocess, "Popen", lambda *a, **k: pytest.fail("git was started"))
    monkeypatch.setattr(sandbox, "run_project_command", lambda *a, **k: pytest.fail("the sandbox was entered"))
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, *args, scratch=scratch)
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_objects(mirror, *args)
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_remote(mirror, *args, key=scratch / "k", known_hosts=scratch / "kh", scratch=scratch)
    for op in gitsafe.OPERATIONS:
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.run_agent(scratch, *args, operation=op)


@pytest.mark.parametrize("bad", ["-x", "--upload-pack=/fake/prog", "-", "--"])
def test_a_ref_starting_with_a_dash_is_refused(bad, mirror, scratch):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "rev-parse", refs=[bad], scratch=scratch)


@pytest.mark.parametrize("bad", ["-x", "--output=/fake/out"])
def test_a_path_starting_with_a_dash_is_refused(bad, mirror, scratch):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "log", paths=[bad], scratch=scratch)


def test_paths_come_after_a_double_dash_and_refs_before(mirror, scratch, monkeypatch):
    seen = _capture_argv(monkeypatch)
    gitsafe.run_mirror(mirror, "log", "--oneline", refs=["main"], paths=["a.txt", "b/c"], scratch=scratch)
    tail = seen[-1][seen[-1].index("log"):]
    assert tail[-4:] == ["main", "--", "a.txt", "b/c"]


def test_a_nul_in_an_argument_is_refused(mirror, scratch):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "log", refs=["a\0b"], scratch=scratch)


def test_hash_object_must_say_no_filters(mirror, scratch):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["hash-object", "-w", "--stdin"])
    gitsafe.guard_call("mirror", ["hash-object", "-w", "--no-filters", "--stdin"])


# ---------------------------------------------------------------- ssh

def _ssh_words(cmd: str) -> list[str]:
    return shlex.split(cmd)


def test_the_ssh_argv_is_pinned(tmp_path):
    key, kh = tmp_path / "push.key", tmp_path / "known_hosts" / "p"
    words = _ssh_words(gitsafe.ssh_command(key, kh))
    assert words == [gitsafe.SSH, "-F", "/dev/null", "-o", f'IdentityFile="{key}"', "-o", "IdentitiesOnly=yes",
                     "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                     "-o", f'UserKnownHostsFile="{kh}"', "-o", "GlobalKnownHostsFile=/dev/null"]


def test_the_ssh_argv_trusts_one_known_hosts_file_and_checks_it_strictly(tmp_path):
    """The three options that decide whose host key counts: moshpit's own file, a refusal of an unknown key, and no
    system-wide file."""
    kh = tmp_path / "known_hosts" / "p"
    words = _ssh_words(gitsafe.ssh_command(tmp_path / "push.key", kh))
    opts = [words[i + 1] for i, w in enumerate(words) if w == "-o"]
    assert f'UserKnownHostsFile="{kh}"' in opts
    assert "StrictHostKeyChecking=yes" in opts
    assert "GlobalKnownHostsFile=/dev/null" in opts
    assert sum(o.startswith(("UserKnownHostsFile=", "GlobalKnownHostsFile=")) for o in opts) == 2


def test_the_ssh_command_survives_a_path_with_spaces_and_quotes(tmp_path):
    key = tmp_path / "a key's dir" / "push.key"
    kh = tmp_path / "known hosts"
    words = _ssh_words(gitsafe.ssh_command(key, kh))
    assert f'IdentityFile="{key}"' in words
    assert f'UserKnownHostsFile="{kh}"' in words


# What ssh does to a path after the shell: it splits an option value at spaces, expands `%` tokens and `${VAR}`, and
# reads backslash escapes. So the tests ask the real ssh what it took. `-G` prints a split list joined by spaces, which
# reads like the whole path: the `~` after the space is what gives a split away, because ssh would then expand it.
ODD_DIRS = {"space": "a data ~", "percent": "p%h%%d", "backslash": "b\\\\s\\t", "quote-and-hash": "it's #1 = $HOME"}


def _real_ssh(cmd: str, *extra: str) -> str:
    words = _ssh_words(cmd)
    r = subprocess.run([words[0], *extra, *words[1:], "nobody@fake.invalid"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "SHELL": "/bin/sh"}, timeout=30)
    return r.stdout + r.stderr


def _identity_files(cmd: str) -> list[str]:
    """The key files ssh takes, each as `<path> type <n>` (-1: not loaded; any other number names the key type and
    differs between ssh versions). The proxy command ends the connection at
    once: no network. ssh's log doubles a backslash."""
    out = _real_ssh(cmd, "-v", "-o", "ProxyCommand=/bin/false")
    return [line.split("identity file ", 1)[1].replace("\\\\", "\\") for line in out.splitlines()
            if "identity file " in line and "-cert type " not in line]


@pytest.mark.parametrize("name", ODD_DIRS.values(), ids=ODD_DIRS.keys())
def test_the_real_ssh_takes_both_paths_unchanged(name, tmp_path):
    d = tmp_path / name
    d.mkdir()
    key, kh = d / "push.key", d / "known_hosts"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    cmd = gitsafe.ssh_command(key, kh)
    assert f"userknownhostsfile {kh}" in _real_ssh(cmd, "-G").splitlines()
    [taken] = _identity_files(cmd)
    path, kind = taken.rsplit(" type ", 1)
    assert path == str(key) and kind != "-1"  # -1: the key was not read


def test_a_missing_deploy_key_never_falls_back_to_the_users_own_keys(tmp_path):
    key = tmp_path / "none" / "push.key"
    assert _identity_files(gitsafe.ssh_command(key, tmp_path / "known_hosts")) == [f"{key} type -1"]


@pytest.mark.parametrize("bad", ['a"b', "a\nb", "a${HOME}b"], ids=["double-quote", "newline", "variable"])
@pytest.mark.parametrize("which", ["key", "known_hosts"])
def test_a_path_ssh_cannot_take_is_refused_without_showing_it(which, bad, tmp_path):
    paths = {"key": tmp_path / "push.key", "known_hosts": tmp_path / "known_hosts", which: tmp_path / bad}
    with pytest.raises(gitsafe.SshPathRefused) as e:
        gitsafe.ssh_command(paths["key"], paths["known_hosts"])
    assert str(e.value) == gitsafe.SshPathRefused.TEXT
    assert str(tmp_path) not in str(e.value)


def test_the_ssh_program_is_a_module_constant_for_tests():
    assert gitsafe.SSH == "/usr/bin/ssh"
    assert gitsafe.EXTRA_PROTOCOLS == ()


def _fake_ssh(tmp_path) -> tuple[Path, Path]:
    log = tmp_path / "ssh.log"
    (tmp_path / "bin").mkdir()
    prog = tmp_path / "bin" / "ssh"  # named ssh: git then does not probe it with -G
    prog.write_text(f"#!/bin/sh\n{{ for a in \"$@\"; do echo \"ARG:$a\"; done; env | sort; }} > '{log}'\nexit 255\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    return prog, log


def _key(tmp_path) -> Path:
    key = tmp_path / "k"
    key.write_text("FAKE KEY, not a key\n")
    key.chmod(0o600)
    return key


def _known_hosts(tmp_path, mode=0o600) -> Path:
    kh = tmp_path / "known_hosts_file"
    kh.write_text("fake.invalid ssh-ed25519 AAAAFAKE\n")
    kh.chmod(mode)
    return kh


def test_a_known_hosts_file_of_another_user_is_not_trusted(tmp_path, monkeypatch):
    kh = _known_hosts(tmp_path)
    gitsafe.check_known_hosts(kh)  # the same file passes for its owner
    monkeypatch.setattr(os, "getuid", lambda: os.stat(kh).st_uid + 1)
    with pytest.raises(gitsafe.HostKeyNotTrusted):
        gitsafe.check_known_hosts(kh)


def test_remote_mode_runs_the_pinned_ssh_through_the_seam(mirror, scratch, tmp_path, monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    for k, v in FAKE_PARENT_ENV.items():
        monkeypatch.setenv(k, v)
    kh, key = _known_hosts(tmp_path), _key(tmp_path)
    r = gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=key, known_hosts=kh,
                           scratch=scratch)
    assert r.returncode != 0
    lines = log.read_text().splitlines()
    args = [ln[4:] for ln in lines if ln.startswith("ARG:")]
    assert args[:12] == ["-F", "/dev/null", "-o", f'IdentityFile="{key}"', "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
                         "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    assert f'UserKnownHostsFile="{kh}"' in args and "GlobalKnownHostsFile=/dev/null" in args
    env = "\n".join(ln for ln in lines if not ln.startswith("ARG:"))
    assert "SSH_AUTH_SOCK" not in env and "fake.invalid:3128" not in env and "/fake/agent.sock" not in env
    assert "GITHUB_TOKEN" not in env and "LD_PRELOAD" not in env


def test_remote_mode_needs_a_trusted_host_key_and_makes_no_network_call(mirror, scratch, tmp_path, monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    key = tmp_path / "push.key"
    with pytest.raises(gitsafe.HostKeyNotTrusted):
        gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=key,
                           known_hosts=tmp_path / "nope", scratch=scratch)
    with pytest.raises(gitsafe.HostKeyNotTrusted):  # not 0600
        gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=key,
                           known_hosts=_known_hosts(tmp_path, 0o644), scratch=scratch)
    assert not log.exists()


def _key_missing(d):
    return d / "none"


def _key_is_a_symlink(d):
    (d / "link").symlink_to(_key(d))
    return d / "link"


def _key_is_a_dir(d):
    (d / "dir").mkdir()
    return d / "dir"


def _key_is_a_pipe(d):
    os.mkfifo(d / "pipe", 0o600)
    return d / "pipe"


def _key_has_no_read_bit(d):
    key = _key(d)
    key.chmod(0o000)  # root could open it, so the mode itself is checked too
    return key


def _key_is_relative(d):
    _key(d)
    return Path("k")  # exists from here, but ssh runs in another directory


def _key_with_mode(mode):
    def arrange(d):
        key = _key(d)
        key.chmod(mode)
        return key
    return arrange


def _key_with_a_nul(d):
    return f"{_key(d)}\0"


BAD_KEYS = {**{f"mode-{m:o}": _key_with_mode(m) for m in (0o644, 0o640, 0o604, 0o620, 0o601)},
            "nul": _key_with_a_nul, "missing": _key_missing, "symlink": _key_is_a_symlink, "directory": _key_is_a_dir,
            "pipe": _key_is_a_pipe, "no-read-bit": _key_has_no_read_bit, "relative": _key_is_relative}


@pytest.mark.parametrize("arrange", BAD_KEYS.values(), ids=BAD_KEYS.keys())
def test_remote_mode_refuses_a_key_that_is_no_readable_plain_file_before_ssh(arrange, mirror, scratch, tmp_path,
                                                                            monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    monkeypatch.chdir(tmp_path)
    key = arrange(tmp_path)
    with pytest.raises(gitsafe.KeyFileRefused) as e:
        gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=key,
                           known_hosts=_known_hosts(tmp_path), scratch=scratch)
    assert str(e.value) == gitsafe.KeyFileRefused.TEXT
    assert str(tmp_path) not in str(e.value)
    assert not log.exists()


def test_remote_mode_allows_ssh_and_the_test_seam_protocols_only(mirror, scratch, tmp_path, monkeypatch):
    seen = _capture_argv(monkeypatch)
    kh = _known_hosts(tmp_path)
    gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=_key(tmp_path),
                       known_hosts=kh, scratch=scratch)
    assert "protocol.ssh.allow=always" in _pairs(seen[-1]) and "protocol.file.allow=always" not in _pairs(seen[-1])
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    gitsafe.run_remote(mirror, "ls-remote", refs=["file:///fake/x.git"], key=_key(tmp_path), known_hosts=kh,
                       scratch=scratch)
    assert "protocol.file.allow=always" in _pairs(seen[-1])


# ---------------------------------------------------------------- the git version

@pytest.mark.parametrize("text", ["git version 2.39.5", "git version 2.30.0", "git version 1.9.1",
                                  "git version 2.40.0", "git version 2.42.9", "git version 0.99"])
def test_git_older_than_2_43_is_refused(text):
    with pytest.raises(gitsafe.GitTooOld) as e:
        gitsafe.check_git_version(text)
    assert "2.43" in str(e.value)


@pytest.mark.parametrize("text", ["git version 2.43.0", "git version 2.44.1", "git version 2.51.2.windows.1",
                                  "git version 3.0.1", "git version 2.43.0-rc1"])
def test_git_2_43_or_newer_passes(text):
    assert gitsafe.check_git_version(text) >= (2, 43)


@pytest.mark.parametrize("text", ["", "hello", "git version", "git version x.y"])
def test_an_unreadable_version_is_refused(text):
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.check_git_version(text)


def test_a_fake_old_git_stops_every_mode(mirror, scratch, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.39.0")
    monkeypatch.setattr(gitsafe.subprocess, "run", lambda *a, **k: pytest.fail("git was started"))
    monkeypatch.setattr(sandbox, "run_project_command", lambda *a, **k: pytest.fail("the sandbox was entered"))
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.run_mirror(mirror, "rev-parse", scratch=scratch)
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.run_objects(mirror, "rev-parse")
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=_key(tmp_path),
                           known_hosts=_known_hosts(tmp_path), scratch=scratch)
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.run_agent(scratch, "rev-parse", operation="read_head")


def test_the_version_is_asked_once(mirror, scratch, monkeypatch):
    n = []
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: (n.append(1), "git version 2.43.0")[1])
    gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=scratch)
    gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=scratch)
    assert len(n) == 1


# ---------------------------------------------------------------- the mirror check


def test_a_good_mirror_runs(mirror, scratch):
    r = gitsafe.run_mirror(mirror, "rev-parse", "--verify", refs=["refs/heads/main^{commit}"], scratch=scratch)
    assert r.returncode == 0 and len(r.stdout.strip()) == 40


def test_a_mirror_that_is_not_0700_is_refused(mirror, scratch):
    mirror.chmod(0o750)
    with pytest.raises(gitsafe.MirrorRefused, match="mode"):
        gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=scratch)


def test_a_mirrors_dir_that_is_not_0700_is_refused(mirror, scratch):
    mirror.parent.chmod(0o755)
    with pytest.raises(gitsafe.MirrorRefused, match="mode"):
        gitsafe.check_mirror(mirror)


def test_a_mirror_owned_by_someone_else_is_refused(mirror, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: os.stat(mirror).st_uid + 1)
    with pytest.raises(gitsafe.MirrorRefused, match="owner"):
        gitsafe.check_mirror(mirror)


def test_a_symlinked_mirror_is_refused(mirror, tmp_path, scratch):
    link = mirror.parent / "link.git"
    link.symlink_to(mirror)
    with pytest.raises(gitsafe.MirrorRefused, match="symlink"):
        gitsafe.run_mirror(link, "rev-parse", "--is-bare-repository", scratch=scratch)


def test_a_symlinked_parent_is_refused(mirror, tmp_path):
    real = tmp_path / "real"
    mirror.parent.rename(real)
    (tmp_path / "mirrors").symlink_to(real)
    with pytest.raises(gitsafe.MirrorRefused, match="symlink"):
        gitsafe.check_mirror(tmp_path / "mirrors" / mirror.name)


def test_a_missing_or_file_mirror_is_refused(tmp_path):
    with pytest.raises(gitsafe.MirrorRefused):
        gitsafe.check_mirror(tmp_path / "mirrors" / "nope.git")
    f = tmp_path / "afile"
    f.write_text("x")
    with pytest.raises(gitsafe.MirrorRefused):
        gitsafe.check_mirror(f)


@pytest.mark.parametrize("rel", ["commondir", "objects/info/alternates", "info/grafts", "shallow",
                                 "info/attributes", "refs/replace/" + "a" * 40])
def test_a_mirror_with_a_forbidden_file_is_refused(rel, mirror, scratch):
    p = mirror / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("/fake/elsewhere\n")
    with pytest.raises(gitsafe.MirrorRefused, match=Path(rel).name):  # the message names the file
        gitsafe.run_mirror(mirror, "rev-parse", "--is-bare-repository", scratch=scratch)


def test_a_dangling_symlink_for_a_forbidden_file_still_counts(mirror, scratch):
    (mirror / "commondir").symlink_to("/fake/nowhere")
    with pytest.raises(gitsafe.MirrorRefused):
        gitsafe.check_mirror(mirror)


def test_remote_mode_checks_the_mirror_too(mirror, scratch, tmp_path):
    (mirror / "commondir").write_text("/fake\n")
    with pytest.raises(gitsafe.MirrorRefused):
        gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=_key(tmp_path),
                           known_hosts=_known_hosts(tmp_path), scratch=scratch)


# ---------------------------------------------------------------- AC6 at the runner level: nothing planted runs


@pytest.fixture
def planted(tmp_path, mirror):
    """A mirror whose config a hostile agent somehow wrote: FAKE programs that touch a marker."""
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\ntouch '{marker}.$$'\ncat\n")
    prog.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for h in ("pre-commit", "reference-transaction", "post-update", "pre-push", "post-commit"):
        (hooks / h).write_text(f"#!/bin/sh\ntouch '{marker}.$$'\n")
        (hooks / h).chmod(0o755)
    with (mirror / "config").open("a") as f:
        f.write(f"[core]\n\tfsmonitor = {prog}\n\thooksPath = {hooks}\n\tsshCommand = {prog}\n\tpager = {prog}\n"
                f"\teditor = {prog}\n\tattributesFile = {tmp_path}/attrs\n"
                f"[diff]\n\texternal = {prog}\n[diff \"t\"]\n\ttextconv = {prog}\n\tcommand = {prog}\n"
                f"[filter \"f\"]\n\tclean = {prog}\n\tsmudge = {prog}\n\tprocess = {prog}\n"
                f"[merge \"m\"]\n\tdriver = {prog} %O %A %B\n"
                f"[credential]\n\thelper = !{prog}\n[gc]\n\tauto = 1\n\tautoDetach = false\n"
                f"[url \"ssh://git@fake.invalid/\"]\n\tinsteadOf = fake:\n")
    (tmp_path / "attrs").write_text("* diff=t filter=f merge=m\n")
    return mirror, marker


def _ran(marker):
    return list(marker.parent.glob(marker.name + ".*"))


def test_control_a_plain_git_call_runs_the_planted_programs(planted):
    mirror, marker = planted
    subprocess.run(["git", "--git-dir", str(mirror), "log", "-p", "--no-color", "main"], capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null"})
    subprocess.run(["git", "--git-dir", str(mirror), "update-ref", "refs/heads/x", "main"], capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null"})
    assert _ran(marker)


def test_the_runner_runs_no_planted_program(planted, scratch, tmp_path, monkeypatch):
    mirror, marker = planted
    prog = tmp_path / "prog.sh"
    c = gitsafe.run_mirror(mirror, "rev-parse", refs=["refs/heads/main"], scratch=scratch).stdout.strip()
    calls = [
        ("log", "-p", "--no-color"), ("diff", "--stat"), ("show", "--stat"), ("cat-file", "-p"),
        ("update-ref", "refs/heads/y", c), ("rev-parse", "--verify"), ("merge-tree", "--write-tree"),
        ("gc",), ("for-each-ref",),
    ]
    refs = {"log": [c], "diff": [c, c], "show": [c], "cat-file": [c], "update-ref": [], "rev-parse": [c],
            "merge-tree": [c, c], "gc": [], "for-each-ref": []}
    for call in calls:
        gitsafe.run_mirror(mirror, *call, refs=refs[call[0]], scratch=scratch)
    gitsafe.run_mirror(mirror, "commit-tree", "-m", "m", refs=[
        gitsafe.run_mirror(mirror, "write-tree", scratch=scratch).stdout.strip()], scratch=scratch)
    gitsafe.run_mirror(mirror, "hash-object", "--no-filters", "-w", "--stdin", scratch=scratch)
    # remote mode: core.sshCommand, insteadOf, credential helpers must not be reached
    monkeypatch.setattr(gitsafe, "SSH", "/bin/false")
    gitsafe.run_remote(mirror, "ls-remote", refs=["ssh://git@fake.invalid/x.git"], key=_key(tmp_path),
                       known_hosts=_known_hosts(tmp_path), scratch=scratch)
    assert not _ran(marker), _ran(marker)
    assert prog.exists()


def test_a_filter_by_hash_object_cannot_be_asked_for(planted, scratch):
    mirror, marker = planted
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.run_mirror(mirror, "hash-object", "-w", "--stdin", "--path=a.txt", scratch=scratch)
    assert not _ran(marker)


# ---------------------------------------------------------------- agent mode


def test_agent_mode_builds_one_sandboxed_env_i_call(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    (repo / ".git").mkdir(parents=True)
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=list(cmd), **kw)
        return sandbox.RunResult(0, stdout="ok\n")

    monkeypatch.setattr(sandbox, "run_project_command", fake)
    monkeypatch.setattr(gitsafe, "_git_version_text", lambda: "git version 2.43.0")
    for k, v in FAKE_PARENT_ENV.items():
        monkeypatch.setenv(k, v)
    r = gitsafe.run_agent(repo, "rev-parse", "--abbrev-ref", "HEAD", operation="read_head",
                          data_dir=tmp_path / "data")
    assert r.returncode == 0 and r.stdout == "ok\n"
    cmd = seen["cmd"]
    assert cmd[:2] == ["/usr/bin/env", "-i"]
    i = cmd.index("/usr/bin/git")
    assert all("=" in w for w in cmd[2:i])
    words = dict(w.split("=", 1) for w in cmd[2:i])
    assert set(words) == (FIXED_KEYS - {"GIT_ATTR_SOURCE"}) | {"GIT_COMMON_DIR"}
    assert words["GIT_DIR"] == str((repo / ".git").resolve()) == words["GIT_COMMON_DIR"]
    assert words["PATH"] == "/usr/bin:/bin" and words["HOME"] == "/tmp" and words["TMPDIR"] == "/tmp"
    for opt in REQUIRED_C:
        assert opt in _pairs(cmd)
    assert cmd[-3:] == ["rev-parse", "--abbrev-ref", "HEAD"]
    assert seen["kind"] == "git" and seen["cwd"] == repo.resolve() and seen["network"] == "none"
    assert not any("/fake/" in w for w in cmd)


def test_agent_mode_uses_the_worktree_registry_not_the_worktrees_dot_git(tmp_path, monkeypatch):
    from tests.conftest import init_repo, run_git
    repo = init_repo(tmp_path / "proj")
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    seen = {}
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: (seen.update(cmd=list(cmd)), sandbox.RunResult(0))[1])
    gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head", cwd=wt)
    words = dict(w.split("=", 1) for w in seen["cmd"][2:seen["cmd"].index("/usr/bin/git")])
    assert words["GIT_DIR"] == str((repo / ".git" / "worktrees" / "wt").resolve())
    assert words["GIT_COMMON_DIR"] == str((repo / ".git").resolve())
    with pytest.raises(gitsafe.AgentRepoRefused):
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head", cwd=tmp_path)


def test_agent_mode_tells_the_sandbox_which_repo_the_worktree_belongs_to(tmp_path, monkeypatch):
    """The sandbox accepts a worktree's `.git` file only when it names the git dir the project repo records, so the
    runner must pass that repo along (without it, every agent-mode call in a worktree is refused)."""
    from tests.conftest import init_repo, run_git
    repo = init_repo(tmp_path / "proj")
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    seen = {}
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: (seen.update(kw), sandbox.RunResult(0))[1])
    gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head", cwd=wt)
    assert seen["repo"] == repo.resolve()


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")
def test_agent_mode_runs_in_a_worktree_through_the_real_sandbox(tmp_path, monkeypatch):
    from tests.conftest import init_repo, run_git
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    repo = init_repo(tmp_path / "proj")
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    r = gitsafe.run_agent(repo, "rev-parse", "--abbrev-ref", "HEAD", operation="read_head", cwd=wt,
                          data_dir=tmp_path / "data")
    assert (r.returncode, r.stdout.strip()) == (0, "task/T-1")


def test_agent_mode_without_a_sandbox_raises_and_runs_no_host_git(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: sandbox.RunResult(None, limit="unavailable", reason="no bwrap"))
    monkeypatch.setattr(gitsafe.subprocess, "run", lambda *a, **k: pytest.fail("host git was started"))
    with pytest.raises(gitsafe.SandboxUnavailable, match="no bwrap"):
        gitsafe.run_agent(repo, "rev-parse", "HEAD", operation="read_head")


@pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
def test_agent_mode_really_runs_in_the_sandbox_and_a_planted_program_stays_off_the_host(tmp_path):
    from tests.conftest import init_repo
    repo = init_repo(tmp_path / "proj")
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\ntouch '{marker}.$$'\n")
    prog.chmod(0o755)
    with (repo / ".git" / "config").open("a") as f:
        f.write(f"[core]\n\tfsmonitor = {prog}\n\thooksPath = {tmp_path}\n\tsshCommand = {prog}\n")
    r = gitsafe.run_agent(repo, "rev-parse", "--verify", operation="read_head", refs=["refs/heads/main^{commit}"])
    assert r.returncode == 0, r.stderr
    assert len(r.stdout.strip()) == 40
    assert not list(tmp_path.glob("ran.*"))
