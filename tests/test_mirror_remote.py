"""The mirror's network side: the pinned known_hosts file and the task-branch push and ls-remote. Remotes are a local
bare repo (the `file` test seam) or a stub ssh that records its argv; there is no real ssh, key, token or forge. Keys
and tokens here are FAKE."""

import base64
import hashlib
import inspect
import logging
import os
import stat
import subprocess
import tempfile
from functools import partial
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, mirror_remote

PID = "toy"
MAIN = "main"
ANY = "a" * 40  # for a call that is refused before the commit matters
REMOTE_URL = "ssh://git@fake.invalid/org/toy.git"


def _blob(keytype: str = "ssh-ed25519", body: bytes = b"\x01" * 32) -> str:
    t = keytype.encode()
    raw = len(t).to_bytes(4, "big") + t + len(body).to_bytes(4, "big") + body
    return base64.b64encode(raw).decode()


KEY_LINE = f"github.example ssh-ed25519 {_blob()}"
KEY_FPR = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(_blob())).digest()).decode().rstrip("=")


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """The base has no git isolation fixture. A temp HOME holding a ~/.ssh that nothing may open, and no git config."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "known_hosts").write_text("fake.invalid ssh-ed25519 AAAAFAKE\n")
    (home / ".ssh" / "config").write_text("Host *\n\tProxyCommand /fake/never\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return home


@pytest.fixture
def home(tmp_path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def data(tmp_path) -> Path:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return d


@pytest.fixture
def made(data) -> Path:
    return mirror.create(data, PID, MAIN, repo_path=None)


@pytest.fixture
def key(tmp_path) -> Path:
    k = tmp_path / "keys" / "FAKE-deploy-key"
    k.parent.mkdir()
    k.write_text("FAKE KEY, not a key\n")
    k.chmod(0o600)
    return k


def git(cwd: Path, *args: str, env_extra: dict | None = None) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd.parent), "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", **(env_extra or {})}
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          env=env).stdout.strip()


def _bare(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": str(path.parent), "GIT_CONFIG_GLOBAL": "/dev/null"})
    return path


@pytest.fixture
def remote(tmp_path) -> Path:
    """A local bare repo standing in for the forge, with a main branch that the mirror must never touch."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "f.txt").write_text("one\n")
    git(src, "add", "f.txt")
    git(src, "commit", "-q", "-m", "one")
    bare = _bare(tmp_path / "remote.git")
    git(src, "push", "-q", str(bare), "main")
    return bare


@pytest.fixture
def file_seam(monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))


def put_task_branch(made: Path, remote: Path, task: str = "a", *, extra_commit: bool = False) -> str:
    """Give the mirror refs/heads/task/<task> with commits from a scratch repo (a fetch by sha)."""
    work = made.parent.parent / f"work-{task}-{int(extra_commit)}"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": str(made.parent.parent), "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_ALLOW_PROTOCOL": "file"})
    (work / "g.txt").write_text(f"{task} {extra_commit}\n")
    git(work, "add", "g.txt")
    git(work, "commit", "-q", "-m", "task")
    sha = git(work, "rev-parse", "HEAD")
    # A test fixture, not the runner: the runner has no fetch (host git never reads an agent repo). The real import is
    # the sandboxed upload-pack of the spec's import step.
    git(made, "-c", "protocol.file.allow=always", "fetch", "-q", "--no-tags", f"file://{work}",
        f"{sha}:refs/moshpit/incoming/{sha[:12]}", env_extra={"GIT_ALLOW_PROTOCOL": "file"})
    assert gitsafe.run_mirror(made, "update-ref", f"refs/heads/task/{task}", sha).returncode == 0  # a test may move it
    return sha


def remote_refs(remote: Path) -> dict[str, str]:
    out = git(remote, "for-each-ref", "--format=%(refname) %(objectname)")
    return {line.split()[0]: line.split()[1] for line in out.splitlines()}


def _fake_ssh(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "ssh.log"
    prog = tmp_path / "bin" / "ssh"
    prog.parent.mkdir(exist_ok=True)
    prog.write_text(
        "#!/bin/sh\n"
        f"{{ for a in \"$@\"; do echo \"ARG:$a\"; done; }} > '{log}'\n"
        # what a failing ssh says: the URL, the key path and a token are all in its stderr
        "echo \"Permission denied (publickey) ssh://git@fake.invalid/org/toy.git key FAKE-deploy-key ghp_FAKE0123 "
        "user:pass@fake.invalid\" >&2\nexit 255\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    return prog, log


# ---------------------------------------------------------------- trust_host


def test_trust_host_writes_the_pinned_file_privately_and_returns_the_fingerprint(data):
    fpr = mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert fpr == KEY_FPR
    f = mirror_remote.known_hosts_path(data, PID)
    assert f == data / "known_hosts" / PID
    assert f.read_text() == KEY_LINE + "\n"
    assert stat.S_IMODE(os.lstat(f).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(f.parent).st_mode) == 0o700


def test_the_fingerprint_is_the_one_ssh_shows(data):
    assert mirror_remote.host_key_fingerprint(KEY_LINE) == KEY_FPR


def test_a_wrong_or_missing_confirmation_writes_nothing(data):
    for bad in ("SHA256:" + "A" * 43, "", KEY_FPR.lower(), KEY_FPR + "x"):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=bad)
        assert e.value.category == "host_key"
    assert not (data / "known_hosts").exists()


GOOD_LINES = [KEY_LINE, f"[git.example]:2222 ssh-ed25519 {_blob()}", f"host-1.example.com ssh-ed25519 {_blob()}",
              f"h ecdsa-sha2-nistp256 {_blob('ecdsa-sha2-nistp256')}", f"h ssh-rsa {_blob('ssh-rsa')}"]


@pytest.mark.parametrize("line", GOOD_LINES)
def test_a_plain_single_host_key_line_is_accepted(line, data):
    fpr = mirror_remote.host_key_fingerprint(line)
    assert mirror_remote.trust_host(data, PID, line, confirmed_fingerprint=fpr) == fpr


BAD_LINES = {
    "empty": "",
    "blank": "   ",
    "two-lines": KEY_LINE + "\n" + KEY_LINE,
    "cert-authority": "@cert-authority " + KEY_LINE,
    "revoked": "@revoked " + KEY_LINE,
    "wildcard": f"*.example ssh-ed25519 {_blob()}",
    "question": f"h?st ssh-ed25519 {_blob()}",
    "several-hosts": f"a.example,b.example ssh-ed25519 {_blob()}",
    "negated": f"!a.example ssh-ed25519 {_blob()}",
    "hashed": f"|1|abcd|efgh ssh-ed25519 {_blob()}",
    "comment-field": KEY_LINE + " me@laptop",
    "options-first": f'command="/fake" {KEY_LINE}',
    "leading-space": " " + KEY_LINE,
    "tab-separated": KEY_LINE.replace(" ", "\t"),
    "nul": KEY_LINE + "\0",
    "unicode-host": f"é.example ssh-ed25519 {_blob()}",
    "unknown-type": f"h ssh-dss {_blob('ssh-dss')}",
    "bad-base64": "h ssh-ed25519 !!!notbase64!!!",
    "junk-in-base64": KEY_LINE + "!!!!",
    "type-mismatch": f"h ssh-ed25519 {_blob('ssh-rsa')}",
    "truncated-blob": "h ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519").decode(),
    "host-with-slash": f"a/b ssh-ed25519 {_blob()}",
    "leading-dash-host": f"-oProxyCommand=x ssh-ed25519 {_blob()}",
}


@pytest.mark.parametrize("line", BAD_LINES.values(), ids=BAD_LINES.keys())
def test_a_host_key_line_outside_the_allow_list_is_refused_and_writes_nothing(line, data):
    """The line's own validation is what refuses it: a matching confirmation cannot rescue a bad line."""
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.host_key_fingerprint(line)
    assert e.value.category == "host_key"
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(data, PID, line, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "host_key"
    assert not (data / "known_hosts").exists()
    assert "/" not in str(e.value)


def test_trusting_again_replaces_the_file_and_never_follows_a_symlink(data, tmp_path):
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("untouched\n")
    f = mirror_remote.known_hosts_path(data, PID)
    f.unlink()
    f.symlink_to(elsewhere)
    other = f"other.example ssh-ed25519 {_blob(body=b'x' * 32)}"
    mirror_remote.trust_host(data, PID, other, confirmed_fingerprint=mirror_remote.host_key_fingerprint(other))
    assert elsewhere.read_text() == "untouched\n"
    assert not f.is_symlink() and f.read_text() == other + "\n"


@pytest.mark.parametrize("how", ["symlink", "wide-mode", "file"])
def test_a_known_hosts_dir_that_is_not_private_and_real_is_refused(how, data, tmp_path):
    kh = data / "known_hosts"
    if how == "symlink":
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        kh.symlink_to(real)
    elif how == "wide-mode":
        kh.mkdir(mode=0o755)
        kh.chmod(0o755)
    else:
        kh.write_text("x")
        kh.chmod(0o700)  # owner and mode are right: only "it is not a directory" refuses it
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "host_key"


def test_a_symlinked_data_dir_is_refused_and_nothing_is_written(data, tmp_path):
    link = tmp_path / "datalink"
    link.symlink_to(data)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(link, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "symlink"
    assert not (data / "known_hosts").exists()


def test_the_pinned_file_is_0600_even_under_a_umask_that_takes_the_owners_write_bit(data):
    before = os.umask(0o200)
    try:
        mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    finally:
        os.umask(before)
    assert stat.S_IMODE(os.lstat(mirror_remote.known_hosts_path(data, PID)).st_mode) == 0o600


def test_a_project_id_outside_the_allow_list_is_refused_here_too(data):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(data, "../x", KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "bad_project_id"


# ---------------------------------------------------------------- the remote URL and the ref allow list

BAD_REMOTES = ["", "-oProxyCommand=x", "--upload-pack=x", "ext::sh -c x", "ssh://u:p@fake.invalid/x.git",
               "http://fake.invalid/x.git", "https://fake.invalid/x.git", "git://fake.invalid/x.git",
               "ssh://fake.invalid/x y", "ssh://fake.invalid/x\n", "git@fake.invalid:org/a b.git",
               "ssh://-oProxyCommand=x/y", "/local/path", "fake.invalid:../../x", "ssh://fake.invalid/x\0",
               "ssh://git@fake.invalid/../etc/x", "git@fake.invalid:../../x"]


@pytest.mark.parametrize("bad", BAD_REMOTES)
def test_a_remote_url_outside_the_allow_list_is_refused_before_anything_runs(bad, made, data, key):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=bad, key=key)
    assert e.value.category == "bad_remote"
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=bad, key=key, ref="refs/heads/task/a", sha=_held(data))
    assert e.value.category == "bad_remote"


# URLs the module's own patterns let through: the runner's stricter allow list is what refuses them
RUNNER_REFUSED_REMOTES = ["-oX@fake.invalid:p", "ssh://-x@fake.invalid/p", "git@fake.invalid:x/-y",
                          "git@fake.invalid:x/.git", "ssh://git@fake.invalid//x", "ssh://git@fake.invalid/" + "a" * 500]


@pytest.mark.parametrize("bad", RUNNER_REFUSED_REMOTES, ids=["dash-scp-user", "dash-ssh-user", "dash-segment",
                                                             "dot-segment", "empty-segment", "too-long"])
def test_a_remote_url_the_runner_refuses_is_a_bad_remote_and_no_ssh_runs(bad, made, data, key, remote, tmp_path,
                                                                        monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    put_task_branch(made, remote)
    for call in (lambda: mirror_remote.ls_remote(data, PID, MAIN, remote=bad, key=key),
                 lambda: mirror_remote.push_ref(data, PID, MAIN, remote=bad, key=key, ref="refs/heads/task/a", sha=_held(data))):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            call()
        assert e.value.category == "bad_remote"
    assert not log.exists()


def test_a_key_path_ssh_cannot_take_is_a_bad_path_and_no_ssh_runs(made, data, key, tmp_path, monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    bad = key.parent / "${HOME}"
    bad.write_text("FAKE KEY, not a key\n")
    bad.chmod(0o600)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=bad)
    assert e.value.category == "bad_path" and str(tmp_path) not in str(e.value)
    assert not log.exists()


def test_a_missing_key_file_is_a_bad_key_for_every_call_and_no_ssh_runs(made, data, key, remote, tmp_path,
                                                                       monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    put_task_branch(made, remote)
    key.unlink()
    for call in (lambda: mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key),
                 lambda: mirror_remote.push_ref(data, PID, MAIN, remote=REMOTE_URL, key=key,
                                                ref="refs/heads/task/a", sha=_held(data))):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            call()
        assert e.value.category == "bad_key" and str(tmp_path) not in str(e.value)
    assert not log.exists()


def test_a_file_remote_is_refused_by_default_even_with_git_env_asking_for_it(made, data, key, remote, monkeypatch):
    """The `file` protocol is a test seam: nothing in the environment can turn it on."""
    assert gitsafe.EXTRA_PROTOCOLS == ()
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=f"file://{remote}", key=key)
    assert e.value.category == "bad_remote"


BAD_REFS = {
    "main": "refs/heads/main",
    "other-branch": "refs/heads/feature",
    "tag": "refs/tags/v1",
    "wildcard": "refs/heads/task/*",
    "wildcard-all": "refs/heads/*",
    "short-name": "task/a",
    "force-plus": "+refs/heads/task/a",
    "force-flag": "--force",
    "force-in-refspec": "refs/heads/task/a:+refs/heads/task/a",
    "delete-empty": "",
    "delete-colon": ":refs/heads/task/a",
    "src-dst": "refs/heads/task/a:refs/heads/main",
    "dotdot": "refs/heads/task/..",
    "dotdot-inside": "refs/heads/task/a..b",
    "leading-dash": "refs/heads/task/-x",
    "slash-inside": "refs/heads/task/a/b",
    "no-id": "refs/heads/task/",
    "lock-suffix": "refs/heads/task/a.lock",
    "space": "refs/heads/task/a b",
    "newline": "refs/heads/task/a\n",
    "unicode": "refs/heads/task/é",
    "too-long": "refs/heads/task/" + "a" * 65,
    "moshpit-internal": "refs/moshpit/pushed/task/a",
    "nul": "refs/heads/task/a\0",
}


@pytest.mark.parametrize("ref", BAD_REFS.values(), ids=BAD_REFS.keys())
def test_a_ref_outside_refs_heads_task_is_refused_and_nothing_is_pushed(ref, made, data, key, remote, file_seam):
    put_task_branch(made, remote)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    before = remote_refs(remote)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref=ref, sha=_held(data))
    assert e.value.category == "bad_ref"
    assert remote_refs(remote) == before


# ---------------------------------------------------------------- push and ls-remote through the local bare remote


def test_push_ref_pushes_the_task_branch_and_only_that(made, data, key, remote, file_seam):
    sha = put_task_branch(made, remote)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    before = remote_refs(remote)
    mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref="refs/heads/task/a", sha=sha)
    after = remote_refs(remote)
    assert after == {**before, "refs/heads/task/a": sha}
    assert after["refs/heads/main"] == before["refs/heads/main"]


def test_a_push_that_is_not_a_fast_forward_is_refused_by_git_and_never_forced(made, data, key, remote, file_seam):
    first = put_task_branch(made, remote)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    url = f"file://{remote}"
    mirror_remote.push_ref(data, PID, MAIN, remote=url, key=key, ref="refs/heads/task/a", sha=first)
    rewritten = put_task_branch(made, remote, extra_commit=True)  # a different commit under the same task name
    assert rewritten != first  # the mirror's task/a now sits beside the remote's, not on top of it
    with pytest.raises(mirror_remote.RemoteFailed) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=url, key=key, ref="refs/heads/task/a", sha=rewritten)
    assert e.value.category == "remote_failed" and isinstance(e.value.exit_code, int)
    assert remote_refs(remote)["refs/heads/task/a"] == first


def test_a_missing_task_branch_in_the_mirror_is_refused(made, data, key, remote, file_seam):
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref="refs/heads/task/nope", sha=ANY)
    assert e.value.category == "missing_ref"


def test_a_branch_that_moved_on_in_the_mirror_is_refused_and_nothing_is_pushed(made, data, key, remote, file_seam):
    asked = put_task_branch(made, remote)
    put_task_branch(made, remote, extra_commit=True)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    before = remote_refs(remote)
    for sha in (asked, "", "HEAD", None):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref="refs/heads/task/a", sha=sha)
        assert e.value.category == "moved"
    assert remote_refs(remote) == before


# ---------------------------------------------------------------- the record of what the remote has


def test_the_pushed_record_is_per_task_and_moves_with_each_push(made, data, remote):
    first = put_task_branch(made, remote)
    second = put_task_branch(made, remote, extra_commit=True)
    a, b = "refs/heads/task/a", "refs/heads/task/b"
    assert mirror_remote.pushed_sha(data, PID, MAIN, remote=REMOTE_URL, ref=a) is None
    for sha in (first, second):
        mirror_remote.set_pushed(data, PID, MAIN, remote=REMOTE_URL, ref=a, sha=sha)
        assert mirror_remote.pushed_sha(data, PID, MAIN, remote=REMOTE_URL, ref=a) == sha
    assert mirror_remote.pushed_sha(data, PID, MAIN, remote=REMOTE_URL, ref=b) is None
    assert git(made, "rev-parse", a) == second  # the branch itself is not touched


def test_the_history_questions_of_a_push(made, data, remote):
    sha = put_task_branch(made, remote)
    first, at = git(remote, "rev-parse", "main"), (data, PID, MAIN)
    assert mirror_remote.contains(*at, sha=sha, older=first) and mirror_remote.contains(*at, sha=sha, older=sha)
    assert not mirror_remote.contains(*at, sha=first, older=sha) and not mirror_remote.contains(*at, sha=sha, older=ANY)
    assert not mirror_remote.contains(*at, sha=sha, older="main")
    count = partial(mirror_remote.count_ahead, *at, sha=sha)
    assert (count(base=first, start=first), count(base=first, start=sha)) == (0, 1)
    beside = put_task_branch(made, remote, "b")
    assert count(base=first, start=beside) is None
    assert [count(base=None, start=sha), count(base=first, start=None), count(base=first, start=ANY),
            count(base=ANY, start=sha)] == [None] * 4


@pytest.mark.parametrize("ref", BAD_REFS.values(), ids=BAD_REFS.keys())
def test_only_a_task_branch_can_be_ready_for_a_push(ref, made, data, remote):
    sha = put_task_branch(made, remote)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.check_ready(data, PID, MAIN, ref=ref, sha=sha)
    assert e.value.category == "bad_ref"


@pytest.mark.parametrize("bad", ["unknown", "zeros", "tree", "branch", "short", "none"])
def test_only_a_commit_the_mirror_has_can_be_recorded(bad, made, data, remote):
    sha = put_task_branch(made, remote)
    at = {"remote": REMOTE_URL, "ref": "refs/heads/task/a"}
    mirror_remote.set_pushed(data, PID, MAIN, **at, sha=sha)
    value = {"unknown": ANY, "zeros": "0" * 40, "tree": git(made, "rev-parse", f"{sha}^{{tree}}"),
             "branch": "refs/heads/task/a", "short": sha[:12], "none": None}[bad]
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.set_pushed(data, PID, MAIN, **at, sha=value)
    assert e.value.category == "git_failed"
    assert mirror_remote.pushed_sha(data, PID, MAIN, **at) == sha  # the record stays


@pytest.mark.parametrize("bad", BAD_REMOTES)
def test_a_record_needs_the_address_of_a_server(bad, made, data, remote):
    sha = put_task_branch(made, remote)
    for call in (lambda: mirror_remote.pushed_sha(data, PID, MAIN, remote=bad, ref="refs/heads/task/a"),
                 lambda: mirror_remote.set_pushed(data, PID, MAIN, remote=bad, ref="refs/heads/task/a", sha=sha)):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            call()
        assert e.value.category == "bad_remote"


@pytest.mark.parametrize("record", ["main last seen", "pushed branch"])
def test_what_was_seen_on_one_server_does_not_count_for_another(record, made, data, key, remote, tmp_path, file_seam):
    """The project moves to a server with another history, for example a public one without the old commits."""
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    other = tmp_path / "other.git"
    git(tmp_path, "clone", "-q", "--bare", str(remote), str(other))
    sha, a, b = put_task_branch(made, remote), f"file://{remote}", f"file://{other}"
    first = remote_refs(remote)["refs/heads/main"]
    if record == "pushed branch":
        mirror_remote.set_pushed(data, PID, MAIN, remote=a, ref="refs/heads/task/a", sha=sha)
        seen = [mirror_remote.pushed_sha(data, PID, MAIN, remote=r, ref="refs/heads/task/a") for r in (a, b)]
        assert seen == [sha, None]
        return
    assert mirror_remote.server_main(data, PID, MAIN, remote=a, key=key).base == first
    for server in (remote, other):
        server_commit(server, f"later-{server.stem}")
    bases = [mirror_remote.server_main(data, PID, MAIN, remote=r, key=key).base for r in (a, b)]
    assert bases == [first, None]


@pytest.mark.parametrize("ref", BAD_REFS.values(), ids=BAD_REFS.keys())
def test_the_pushed_record_takes_only_a_task_branch(ref, made, data, remote):
    sha = put_task_branch(made, remote)
    before = git(made, "for-each-ref")
    for call in (lambda: mirror_remote.pushed_sha(data, PID, MAIN, remote=REMOTE_URL, ref=ref),
                 lambda: mirror_remote.set_pushed(data, PID, MAIN, remote=REMOTE_URL, ref=ref, sha=sha)):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            call()
        assert e.value.category == "bad_ref"
    assert git(made, "for-each-ref") == before


# ---------------------------------------------------------------- the server's main


def server_commit(remote: Path, name: str) -> str:
    """One more commit on the server's main, which the mirror does not have."""
    work = remote.parent / f"server-{name}"
    git(remote.parent, "-c", "protocol.file.allow=always", "clone", "-q", str(remote), str(work))
    git(work, "commit", "-q", "--allow-empty", "-m", name)
    git(work, "push", "-q", "origin", "HEAD:main")
    return git(work, "rev-parse", "HEAD")


def test_the_servers_main_is_the_base_and_the_last_one_seen_stays_so(made, data, key, remote, file_seam):
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    first = remote_refs(remote)["refs/heads/main"]

    def ask():
        return mirror_remote.server_main(data, PID, MAIN, remote=f"file://{remote}", key=key)

    assert ask() == (first, None)  # the mirror has no such commit and has seen none
    put_task_branch(made, remote)  # brings the server's main in as an ancestor
    assert ask() == (first, first)
    second = server_commit(remote, "second")
    assert ask() == (second, first)  # someone merged on the server: the last one seen
    put_task_branch(made, remote, extra_commit=True)
    assert ask() == (second, second)


def test_the_mirrors_own_main_is_never_the_base(made, data, key, remote, file_seam):
    ahead = put_task_branch(made, remote)
    git(made, "update-ref", "refs/heads/main", ahead)
    second = server_commit(remote, "second")
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert mirror_remote.server_main(data, PID, MAIN, remote=f"file://{remote}", key=key) == (second, None)


def test_a_server_without_that_main_is_refused(made, data, key, remote, file_seam):
    main = remote_refs(remote)["refs/heads/main"]
    git(remote, "update-ref", "refs/heads/x/refs/heads/main", main)  # the pattern also matches the end of a name
    git(remote, "update-ref", "-d", "refs/heads/main")
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.server_main(data, PID, MAIN, remote=f"file://{remote}", key=key)
    assert e.value.category == "no_server_main"


def _block(ref: Path, sha: str) -> None:
    """A folder where the ref's file goes, so the ref cannot be written."""
    ref.mkdir(parents=True)
    (ref / "x").write_text(sha + "\n")


def test_a_pushed_record_that_cannot_be_written_is_a_git_failure(made, data, remote):
    sha, ref = put_task_branch(made, remote), "refs/heads/task/a"
    _block(made / mirror_remote._pushed_ref(REMOTE_URL, ref), sha)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.set_pushed(data, PID, MAIN, remote=REMOTE_URL, ref=ref, sha=sha)
    assert e.value.category == "git_failed"


def test_a_main_that_cannot_be_noted_as_seen_is_refused(made, data, key, remote, file_seam):
    sha = put_task_branch(made, remote)  # brings the server's main into the mirror
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    _block(made / mirror_remote._seen_ref(f"file://{remote}"), sha)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.server_main(data, PID, MAIN, remote=f"file://{remote}", key=key)
    assert e.value.category == "git_failed"


def test_push_runs_only_on_a_checked_mirror(made, data, key, remote, file_seam):
    put_task_branch(made, remote)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    (made / "commondir").write_text("/fake/elsewhere\n")
    before = remote_refs(remote)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref="refs/heads/task/a", sha=_held(data))
    assert e.value.category == "commondir"
    assert remote_refs(remote) == before


def test_ls_remote_lists_only_task_branches(made, data, key, remote, file_seam):
    sha = put_task_branch(made, remote)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    url = f"file://{remote}"
    assert mirror_remote.ls_remote(data, PID, MAIN, remote=url, key=key) == {}
    mirror_remote.push_ref(data, PID, MAIN, remote=url, key=key, ref="refs/heads/task/a", sha=sha)
    assert mirror_remote.ls_remote(data, PID, MAIN, remote=url, key=key) == {"refs/heads/task/a": sha}


def test_ls_remote_leaves_out_a_nested_branch_that_the_pattern_also_matches(made, data, key, remote, file_seam):
    main = remote_refs(remote)["refs/heads/main"]
    git(remote, "update-ref", "refs/heads/task/a/b", main)  # `task/*` matches across slashes
    git(remote, "update-ref", "refs/heads/task/c", main)
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert mirror_remote.ls_remote(data, PID, MAIN, remote=f"file://{remote}", key=key) == {"refs/heads/task/c": main}


def test_push_ref_over_the_pinned_ssh_reaches_the_remote(made, data, key, remote, tmp_path, monkeypatch):
    """No file seam: git starts the stub ssh, which serves the local bare repo."""
    sha = put_task_branch(made, remote)
    prog = tmp_path / "bin" / "ssh"
    prog.parent.mkdir()
    prog.write_text(f"#!/bin/sh\nexec env -i PATH=/usr/bin:/bin git receive-pack '{remote}'\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    mirror_remote.push_ref(data, PID, MAIN, remote=REMOTE_URL, key=key, ref="refs/heads/task/a", sha=sha)
    assert remote_refs(remote)["refs/heads/task/a"] == sha


# ---------------------------------------------------------------- the pinned ssh (a stub that records its argv)


def test_without_a_trusted_host_key_no_ssh_runs(made, data, key, tmp_path, monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    for call in (lambda: mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key),
                 lambda: mirror_remote.push_ref(data, PID, MAIN, remote=REMOTE_URL, key=key,
                                                ref="refs/heads/task/a", sha=_held(data))):
        with pytest.raises(mirror.MirrorUnavailable) as e:
            call()
        assert e.value.category == "host_key"
    assert not log.exists()


def test_a_known_hosts_file_that_is_not_private_stops_the_call_before_ssh(made, data, key, tmp_path, monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    mirror_remote.known_hosts_path(data, PID).chmod(0o644)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key)
    assert e.value.category == "host_key" and not log.exists()


def test_a_hung_remote_call_is_killed_and_reported_without_its_command_line(made, data, key, tmp_path, monkeypatch,
                                                                           caplog):
    prog = tmp_path / "bin" / "ssh"
    prog.parent.mkdir()
    prog.write_text("#!/bin/sh\nexec sleep 20\n")  # a blocked connection; the call's own timeout ends it
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    with caplog.at_level(logging.DEBUG), pytest.raises(mirror_remote.RemoteFailed) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key, timeout=0.5)
    assert e.value.exit_code is None and e.value.category == "remote_failed"
    assert str(key) not in caplog.text + str(e.value) + repr(vars(e.value)) and "fake.invalid" not in caplog.text


def test_a_remote_that_floods_output_is_cut_and_reported_without_its_command_line(made, data, key, tmp_path,
                                                                                  monkeypatch, caplog):
    prog = tmp_path / "bin" / "ssh"
    prog.parent.mkdir()
    prog.write_text("#!/bin/sh\nhead -c 9000000 /dev/zero >&2\nexit 1\n")  # stderr goes straight to the runner's pipe: over its cap
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    with caplog.at_level(logging.DEBUG), pytest.raises(mirror_remote.RemoteFailed) as e:
        mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key)
    assert e.value.exit_code is None and e.value.category == "remote_failed"
    assert str(key) not in caplog.text + str(e.value) + repr(vars(e.value)) and "fake.invalid" not in caplog.text


def test_a_failure_while_writing_the_known_hosts_file_leaves_no_tmp_and_no_path_in_the_error(data, tmp_path):
    (data / "known_hosts").mkdir(mode=0o700)
    (data / "known_hosts" / PID).mkdir()  # the final name is taken by a directory: the replace fails
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "host_key" and str(tmp_path) not in str(e.value)
    assert [p.name for p in (data / "known_hosts").iterdir()] == [PID]


def test_a_known_hosts_dir_that_cannot_be_made_leaks_no_path(tmp_path):
    """A data dir so deep that `<data>/known_hosts` is over the path limit: the mkdir fails for every user, root
    too."""
    deep = tmp_path
    limit = os.pathconf(tmp_path, "PC_PATH_MAX") - 1  # the NUL byte
    while limit - len(os.fsencode(deep)) > 5:
        deep = deep / ("d" * min(200, limit - len(os.fsencode(deep)) - 5))
    deep.mkdir(parents=True)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.trust_host(deep, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    assert e.value.category == "host_key" and str(tmp_path) not in str(e.value)


def test_ls_remote_uses_the_projects_pinned_known_hosts_and_the_deploy_key_only(made, data, key, tmp_path,
                                                                               monkeypatch):
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    with pytest.raises(mirror_remote.RemoteFailed):
        mirror_remote.ls_remote(data, PID, MAIN, remote=REMOTE_URL, key=key)
    args = [line[4:] for line in log.read_text().splitlines() if line.startswith("ARG:")]
    assert args[args.index("-F") + 1] == "/dev/null"
    assert f'IdentityFile="{key}"' in args
    assert f"UserKnownHostsFile=\"{data / 'known_hosts' / PID}\"" in args
    assert "IdentitiesOnly=yes" in args and "StrictHostKeyChecking=yes" in args and "BatchMode=yes" in args


def test_a_failing_push_leaks_no_secret_key_path_or_full_url_in_the_error_or_the_logs(made, data, key, remote,
                                                                                     tmp_path, monkeypatch, caplog):
    prog, _ = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    sha = put_task_branch(made, remote)
    with caplog.at_level(logging.DEBUG), pytest.raises(mirror_remote.RemoteFailed) as e:
        mirror_remote.push_ref(data, PID, MAIN, remote=REMOTE_URL, key=key, ref="refs/heads/task/a", sha=sha)
    err = e.value
    seen = " ".join([str(err), repr(err), repr(err.args), repr(vars(err)), caplog.text,
                     *(str(r.getMessage()) for r in caplog.records)])
    for secret in (str(key), "FAKE-deploy-key", "ghp_FAKE0123", "user:pass@", REMOTE_URL, "git@fake.invalid",
                   "fake.invalid", str(tmp_path), "Permission denied"):
        assert secret not in seen, secret
    assert err.category == "remote_failed" and err.exit_code is not None
    assert len(err.output_hash) == 8  # a short hash, so the same failure can be recognised without its text


# ---------------------------------------------------------------- ~/.ssh is never opened


def test_trust_and_push_never_open_the_users_ssh_folder(made, data, key, remote, file_seam, home):
    ssh_dir = home / ".ssh"
    snapshot = {p.name: (p.read_bytes(), os.lstat(p).st_mtime_ns) for p in ssh_dir.iterdir()}
    ssh_dir.chmod(0o000)  # any open, stat of a child or listing of it now fails
    try:
        sha = put_task_branch(made, remote)
        mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
        mirror_remote.push_ref(data, PID, MAIN, remote=f"file://{remote}", key=key, ref="refs/heads/task/a", sha=sha)
        mirror_remote.ls_remote(data, PID, MAIN, remote=f"file://{remote}", key=key)
    finally:
        ssh_dir.chmod(0o700)
    assert {p.name: (p.read_bytes(), os.lstat(p).st_mtime_ns) for p in ssh_dir.iterdir()} == snapshot
    assert sorted(p.name for p in home.iterdir()) == [".ssh"]  # nothing new beside it either


def test_the_module_reads_no_environment_and_no_home():
    text = Path(mirror_remote.__file__).read_text()
    for banned in ("os.environ", "expanduser", "Path.home", "getenv", ".ssh"):
        assert banned not in text


def _held(d) -> str:
    """The commit the mirror under `d` holds for task a, or any sha when there is none."""
    ref = Path(d or "/none") / "mirrors" / f"{PID}.git" / "refs/heads/task/a" if "\0" not in str(d) else None
    return ref.read_text().strip() if ref and ref.is_file() else ANY


PUBLIC = {
    "known_hosts_path": lambda d, key: mirror_remote.known_hosts_path(d, PID),
    "known_hosts_file": lambda d, key: mirror_remote.known_hosts_file(d, PID),
    "host_key_fingerprint": lambda d, key: mirror_remote.host_key_fingerprint(d),
    "trust_host": lambda d, key: mirror_remote.trust_host(d, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR),
    "ls_remote": lambda d, key: mirror_remote.ls_remote(d, PID, MAIN, remote=REMOTE_URL, key=key),
    "push_ref": lambda d, key: mirror_remote.push_ref(d, PID, MAIN, remote=REMOTE_URL, key=key,
                                                     ref="refs/heads/task/a", sha=_held(d)),
    "server_main": lambda d, key: mirror_remote.server_main(d, PID, MAIN, remote=REMOTE_URL, key=key),
    "plan_ref": lambda d, key: mirror_remote.plan_ref(1, MAIN),
    "push_plan_ref": lambda d, key: mirror_remote.push_plan_ref(d, PID, MAIN, remote=REMOTE_URL, key=key, number=1,
                                                               sha=_held(d)),
    "plan_on_server": lambda d, key: mirror_remote.plan_on_server(d, PID, MAIN, remote=REMOTE_URL, key=key, number=1),
    "check_plan_ready": lambda d, key: mirror_remote.check_plan_ready(d, PID, MAIN, number=1, sha=ANY),
    "pushed_sha": lambda d, key: mirror_remote.pushed_sha(d, PID, MAIN, remote=REMOTE_URL, ref="refs/heads/task/a"),
    "set_pushed": lambda d, key: mirror_remote.set_pushed(d, PID, MAIN, remote=REMOTE_URL, ref="refs/heads/task/a", sha=ANY),
    "check_ready": lambda d, key: mirror_remote.check_ready(d, PID, MAIN, ref="refs/heads/task/a", sha=ANY),
    "contains": lambda d, key: mirror_remote.contains(d, PID, MAIN, sha=ANY, older=ANY),
    "count_ahead": lambda d, key: mirror_remote.count_ahead(d, PID, MAIN, base=ANY, start=ANY, sha=ANY),
    "adds_nothing": lambda d, key: mirror_remote.adds_nothing(d, PID, MAIN, remote=REMOTE_URL, start=ANY, sha=ANY),
    # the host key scan of `mirror trust-host`: tests/test_mirror_trust_host.py
    "remote_host": lambda d, key: mirror_remote.remote_host(REMOTE_URL),
    "scan_host_key": lambda d, key: mirror_remote.scan_host_key("fake.invalid", 22),
    "pinned_host_key": lambda d, key: mirror_remote.pinned_host_key(d, PID),
    # the forge's side of `mirror setup`: tests/test_mirror_setup.py
    "check_access": lambda d, key: mirror_remote.check_access(d, PID, key),
    "check_host_key": lambda d, key: mirror_remote.check_host_key(d, PID),
    "check_main": lambda d, key: mirror_remote.check_main(d, PID, "main"),
    "fetch_main": lambda d, key: mirror_remote.fetch_main(d, PID, MAIN, remote=REMOTE_URL, key=key),
}
NETWORK = ["ls_remote", "push_ref", "push_plan_ref", "plan_on_server", "server_main", "fetch_main"]
LOCAL = ["pushed_sha", "set_pushed", "check_ready", "check_plan_ready", "contains", "count_ahead", "adds_nothing"]  # on the mirror only


def _fixed(err: mirror.MirrorUnavailable, tmp_path: Path, category: str) -> None:
    assert err.category == category and str(err) == mirror.MESSAGES[category]
    assert str(tmp_path) not in str(err) and err.__suppress_context__ | (err.__context__ is None)


def test_the_table_names_every_public_function_of_the_remote_side():
    public = {n for n, f in vars(mirror_remote).items()
              if not n.startswith("_") and inspect.isfunction(f) and f.__module__ == mirror_remote.__name__}
    assert public == set(PUBLIC)


@pytest.mark.parametrize("entry,arg,category", [
    *((e, "nul", "unreadable") for e in ["trust_host", *LOCAL, *NETWORK]),
    *((e, None, "unreadable") for e in ["known_hosts_path", "known_hosts_file", "pinned_host_key", "trust_host",
                                        "check_access", "check_host_key", "check_main", *LOCAL, *NETWORK]),
    ("host_key_fingerprint", None, "host_key"),
])
def test_an_odd_data_dir_or_line_is_a_fixed_category(entry, arg, category, data, key, tmp_path):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        PUBLIC[entry](str(data) + "\0" if arg else None, key)
    _fixed(e.value, tmp_path, category)


@pytest.fixture
def trusted(made, data, remote, tmp_path, monkeypatch) -> Path:
    """A project that could push; the ssh is a stub and its log stays empty."""
    prog, log = _fake_ssh(tmp_path)
    monkeypatch.setattr(gitsafe, "SSH", str(prog))
    mirror_remote.trust_host(data, PID, KEY_LINE, confirmed_fingerprint=KEY_FPR)
    put_task_branch(made, remote)
    git(made, "update-ref", "refs/moshpit/plan/1", _held(data))
    return log


@pytest.mark.parametrize("bad", ["a\0b", None, 5], ids=["nul", "none", "number"])
@pytest.mark.parametrize("entry", NETWORK)
def test_a_key_that_is_no_path_is_a_bad_key(entry, bad, trusted, data, tmp_path):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        PUBLIC[entry](data, bad)
    _fixed(e.value, tmp_path, "bad_key")
    assert not trusted.exists()


@pytest.mark.parametrize("entry", NETWORK)
def test_a_deploy_key_others_can_read_is_a_bad_key_and_no_ssh_runs(entry, trusted, data, key, tmp_path):
    key.chmod(0o644)
    with pytest.raises(mirror.MirrorUnavailable) as e:
        PUBLIC[entry](data, key)
    _fixed(e.value, tmp_path, "bad_key")
    assert not trusted.exists()


@pytest.mark.parametrize("timeout", [0, -1, None, "5", float("inf"), float("nan"), True])
@pytest.mark.parametrize("call", NETWORK)
def test_a_time_limit_that_is_none_is_named_as_such(call, timeout, trusted, data, key, tmp_path):
    kw = {"remote": REMOTE_URL, "key": key, "timeout": timeout}
    with pytest.raises(mirror.MirrorUnavailable) as e:
        if call == "push_ref":
            mirror_remote.push_ref(data, PID, MAIN, ref="refs/heads/task/a", sha=_held(data), **kw)
        elif call == "push_plan_ref":
            mirror_remote.push_plan_ref(data, PID, MAIN, number=1, sha=_held(data), **kw)
        elif call == "plan_on_server":
            mirror_remote.plan_on_server(data, PID, MAIN, number=1, **kw)
        else:
            getattr(mirror_remote, call)(data, PID, MAIN, **kw)
    _fixed(e.value, tmp_path, "bad_timeout")
    assert not trusted.exists()


@pytest.mark.parametrize("entry", NETWORK)
def test_a_missing_temp_folder_is_a_fixed_category(entry, trusted, data, key, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "no-such-folder"))
    with pytest.raises(mirror.MirrorUnavailable) as e:
        PUBLIC[entry](data, key)
    _fixed(e.value, tmp_path, "unreadable")


RAISED = sorted((c for c in vars(gitsafe).values()
                 if isinstance(c, type) and issubclass(c, gitsafe.RunnerError)), key=lambda c: c.__name__)
ITS_OWN = {gitsafe.HostKeyNotTrusted: "host_key", gitsafe.KeyFileRefused: "bad_key",
           gitsafe.SshPathRefused: "bad_path"}


def _fails_with(cls: type):
    def call(*args, **kwargs):
        if cls in (gitsafe.RunnerTimeout, gitsafe.OutputTooLarge, gitsafe.AgentRepoRefused, gitsafe.SshPathRefused,
                   gitsafe.KeyFileRefused, gitsafe.PackTooLarge):
            raise cls()
        raise cls("/host/secret/path")
    return call


@pytest.mark.parametrize("cls", [*RAISED, OSError, ValueError, RuntimeError], ids=lambda c: c.__name__)
@pytest.mark.parametrize("entry,runner", [("push_ref", "run_mirror"), ("push_ref", "run_remote"),
                                          ("ls_remote", "run_remote"), ("server_main", "run_remote")])
def test_every_runner_error_of_both_git_calls_is_a_fixed_category(entry, runner, cls, trusted, data, key, tmp_path,
                                                                  monkeypatch):
    local = runner == "run_mirror"
    monkeypatch.setattr(gitsafe, runner, _fails_with(cls))
    with pytest.raises(mirror.MirrorUnavailable) as e:
        PUBLIC[entry](data, key)
    if cls is gitsafe.MirrorRefused:
        category = "unreadable"
    elif cls in ITS_OWN:
        category = ITS_OWN[cls]
    elif not issubclass(cls, gitsafe.RunnerError):
        category = "unreadable"
    elif cls is gitsafe.GitTooOld:
        category = "git_too_old"
    elif not local and cls in (gitsafe.RunnerTimeout, gitsafe.OutputTooLarge):
        category = "remote_failed"
    elif not local and cls is gitsafe.ArgRefused:
        category = "bad_remote"
    else:
        category = "git_failed"
    _fixed(e.value, tmp_path, category)


@pytest.mark.parametrize("entry", NETWORK)
def test_the_log_names_the_runner_error_behind_a_git_failure(entry, trusted, data, key, monkeypatch, caplog):
    monkeypatch.setattr(gitsafe, "run_remote", _fails_with(gitsafe.GitTooOld))
    with pytest.raises(mirror.MirrorUnavailable, match="too old"):
        PUBLIC[entry](data, key)
    assert "GitTooOld" in caplog.text and "secret" not in caplog.text
