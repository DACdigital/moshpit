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
                          check=True, capture_output=True, text=True, errors="surrogateescape").stdout.strip()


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
env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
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
    assert after["refs/remotes/origin/main"] == _git(origin, "rev-parse", "main")  # the fetch itself worked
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


@pytest.mark.parametrize("narrowed", [False, True])  # a narrowed clone lists the remote before it fetches
def test_a_remote_that_does_not_answer_does_not_hold_the_reading_up(pair, tmp_path, monkeypatch, narrowed):
    _, clone = pair
    if narrowed:
        _git(clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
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


# ---- a remote played by a script that stands in for the person's ssh

_ADDRESS = "git@example.invalid:o/r.git"
# the script is a child of the fetch: what it runs on the two repositories must not inherit the fetch's git env
_UNSET = "unset GIT_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES\n"


def _through_ssh(clone, tmp_path, monkeypatch, script, config=""):
    server = tmp_path / "fake-ssh"
    server.write_text(script)
    server.chmod(0o755)
    own = tmp_path / "global"
    own.write_text(f"[core]\n\tsshCommand = {server}\n[ssh]\n\tvariant = simple\n{config}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own))
    _git(clone, "config", "remote.origin.url", _ADDRESS)


@pytest.mark.parametrize("name", ["a\u2028b", "c\u0085d", "x\u2028", os.fsdecode(b"caf\xe9")])
def test_a_branch_with_an_odd_name_is_fetched_as_it_is(pair, name):
    origin, clone = pair
    _git(origin, "checkout", "-q", "-b", name)
    assert fetched_state(clone)["fetch_problem"] is None  # new here
    _git(clone, "checkout", "-q", "-b", name, "--track", f"origin/{name}")
    _commit(origin, "two")
    state = fetched_state(clone)  # known here, and the current one
    assert (state["fetch_problem"], state["behind"]) == (None, 1)
    _git(origin, "checkout", "-q", "main")
    _git(origin, "branch", "-D", name)
    assert fetched_state(clone)["fetch_problem"] == "the current branch's upstream was not fetched"


@pytest.mark.parametrize("how", ["through a link", "relative", "through a link, a link to outside"])
def test_the_include_of_a_project_file_is_dropped_however_the_project_is_named(pair, tmp_path, monkeypatch, how):
    _, clone = pair
    link = tmp_path / "lnk"
    link.symlink_to(clone)
    program, marker = _marker(tmp_path)
    settings = f"[core]\n\tsshCommand = {program}\n"
    included = clone / "settings"
    if "outside" in how:
        (tmp_path / "outside").write_text(settings)
        included.symlink_to(tmp_path / "outside")
        included = link / "settings"
    else:
        included.write_text(settings)
    _, own_marker = _marker(tmp_path, "own-ssh")
    config = tmp_path / "global"
    config.write_text(f"[core]\n\tsshCommand = {tmp_path / 'own-ssh.sh'}\n[include]\n\tpath = {included}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(clone, "config", "remote.origin.url", _ADDRESS)
    monkeypatch.chdir(tmp_path)
    state = fetched_state("clone" if how == "relative" else link)
    assert own_marker.exists() and not marker.exists()
    assert state["fetch_problem"] == "the remote could not be reached, or it refused the sign-in"


def test_what_the_persons_ssh_and_sign_in_get(pair, tmp_path, monkeypatch):
    _, clone = pair
    seen = tmp_path / "seen"
    # git takes the count out of ssh's environment and leaves the entries, so the script counts them again
    script = (f"#!/bin/sh\nexport GIT_CONFIG_COUNT=$(env | grep -c '^GIT_CONFIG_KEY_')\n"
              f"{{ git config --type=bool --get http.sslVerify\n git config --get-all credential.helper\n"
              f" git config --get fetch.fsckObjects\n git config --get transfer.fsckObjects\n"
              f' echo "ask=$GIT_ASKPASS$SSH_ASKPASS format=$GIT_DEFAULT_REF_FORMAT"\n }} > {seen}\nexit 1\n')
    for name in ("GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.setenv(name, "/bin/false")  # it would open a window for a host the repository names
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", "reftable")
    _through_ssh(clone, tmp_path, monkeypatch, script,
                 "[http]\n\tsslVerify\n[credential]\n\thelper = one\n\thelper =\n\thelper = two\n"
                 "[fetch]\n\tfsckObjects = true\n[transfer]\n\tfsckObjects\n")
    fetched_state(clone)
    lines = seen.read_text().splitlines()
    assert lines[0] == "true"  # a key with no value means true
    assert lines[1:4] == ["one", "", "two"]  # a written empty value resets the list
    assert lines[4:] == ["true", "true", "ask= format="]


def test_a_tracking_ref_that_somebody_moved_meanwhile_keeps_their_value(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _commit(origin, "two")
    theirs = _git(clone, "commit-tree", "-m", "theirs", "HEAD^{tree}")
    _through_ssh(clone, tmp_path, monkeypatch, f"#!/bin/sh\n{_UNSET}"
                 f"git -C {clone} update-ref refs/remotes/origin/main {theirs}\nexec git upload-pack {origin}\n")
    state = fetched_state(clone)
    assert state["fetch_problem"] == "1 remote branch could not be updated here"
    assert _git(clone, "rev-parse", "refs/remotes/origin/main") == theirs


@pytest.mark.parametrize("link, to", [("refs/remotes/origin", "../heads"), ("refs/remotes/origin/feature", "../../heads"),
                                      ("logs/refs/remotes/origin", "../heads"), ("refs/remotes", "heads")])
def test_a_linked_folder_of_the_tracking_refs_is_not_written_through(pair, link, to):
    origin, clone = pair
    _git(origin, "branch", "feature/main")
    assert fetched_state(clone)["fetch_problem"] is None
    _git(clone, "pack-refs", "--all")
    path = clone / ".git" / link
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(to)
    for branch in ("main", "feature/main"):
        _git(origin, "checkout", "-q", branch)
        _commit(origin, f"on-{branch.replace('/', '-')}")
    before = (_git(clone, "rev-parse", "refs/heads/main"), _git(clone, "reflog", "show", "refs/heads/main"))
    state = fetched_state(clone)
    assert "could not be updated here" in state["fetch_problem"] and state["last_fetch"] is None
    assert (_git(clone, "rev-parse", "refs/heads/main"), _git(clone, "reflog", "show", "refs/heads/main")) == before
    assert _git(clone, "for-each-ref", "--format=%(refname)", "refs/heads") == "refs/heads/main"


@pytest.mark.parametrize("tagged", [False, True])  # a tag named like the branch makes git's short names longer
@pytest.mark.parametrize("why", ["the refspec maps elsewhere", "the branch is gone from the remote"])
def test_numbers_are_not_called_fresh_when_the_upstream_was_not_fetched(pair, why, tagged):
    origin, clone = pair
    if tagged:
        _git(clone, "tag", "main")
    if "refspec" in why:
        _git(clone, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/up/*")
        _git(clone, "update-ref", "refs/remotes/up/main", "HEAD")
        _commit(origin, "two")
        _git(origin, "branch", "new")
    else:
        _git(origin, "checkout", "-q", "-b", "other")
        _git(origin, "branch", "-D", "main")
    state = fetched_state(clone)
    assert state["fetch_problem"] == "the current branch's upstream was not fetched"
    assert state["last_fetch"] is None
    assert "refs/remotes/origin/new" not in _refs(clone)


def test_the_upstreams_remote_is_fetched_when_a_tag_is_named_like_the_branch(pair, tmp_path):
    origin, clone = pair
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(other)], check=True)
    _git(clone, "remote", "add", "up", f"file://{other}")
    _git(clone, "fetch", "-q", "up")
    _git(clone, "branch", "--set-upstream-to=up/main")
    _git(clone, "tag", "main")
    _commit(other, "two")
    state = fetched_state(clone)
    assert (state["fetch_problem"], state["branch"], state["upstream"], state["behind"]) == (None, "main", "up/main", 1)


def test_an_upstream_that_is_a_link_is_not_called_fresh(pair):
    origin, clone = pair
    _git(clone, "symbolic-ref", "refs/remotes/origin/main", "refs/remotes/origin/gone")
    _commit(origin, "two")
    state = fetched_state(clone)
    assert state["fetch_problem"] == "1 remote branch could not be updated here" and state["last_fetch"] is None


def test_a_project_named_with_two_dots_after_a_link_is_the_one_the_system_finds(pair, tmp_path):
    _, clone = pair
    (tmp_path / "deep" / "sub").mkdir(parents=True)
    clone.rename(tmp_path / "deep" / "clone")
    (tmp_path / "lnk").symlink_to(tmp_path / "deep" / "sub")
    assert fetched_state(tmp_path / "lnk" / ".." / "clone")["fetch_problem"] is None


def _slow_ssh(clone, tmp_path, monkeypatch, origin):
    _through_ssh(clone, tmp_path, monkeypatch, f"#!/bin/sh\n{_UNSET}sleep 4\nexec git upload-pack {origin}\n")


def test_listing_the_remote_and_fetching_share_one_time_limit(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _git(clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")  # lists first
    _commit(origin, "two")
    _slow_ssh(clone, tmp_path, monkeypatch, origin)
    assert fetched_state(clone, timeout=6)["fetch_problem"] == "the fetch took more than 6 seconds"


def test_fetching_and_updating_share_one_time_limit(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _commit(origin, "two")
    _slow_ssh(clone, tmp_path, monkeypatch, origin)
    _counting_git(tmp_path, monkeypatch, 'case "$*" in *update-ref*) sleep 10;; esac\n')
    # the fetch takes 4 of the 12 seconds: 8 to spare on a slow machine, and 8 are too few for the update
    assert fetched_state(clone, timeout=12)["fetch_problem"].endswith("could not be updated here")


def test_a_single_branch_clone_gets_only_what_it_tracks(pair, tmp_path):
    origin, _ = pair
    single = tmp_path / "single"
    subprocess.run(["git", "clone", "-q", "--single-branch", f"file://{origin}", str(single)], check=True)
    _git(origin, "checkout", "-q", "-b", "secret")
    _commit(origin, "secret")
    secret = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    _commit(origin, "two")
    state = fetched_state(single)
    assert (state["fetch_problem"], state["behind"]) == (None, 1)
    assert set(_refs(single, "refs/remotes")) == {"refs/remotes/origin/HEAD", "refs/remotes/origin/main"}
    assert subprocess.run(["git", "-C", str(single), "cat-file", "-e", secret], capture_output=True).returncode != 0


def _counting_git(tmp_path, monkeypatch, before=""):
    """A `git` first on PATH that notes each start, then does what `before` says, then is git."""
    log, folder = tmp_path / "starts", tmp_path / "bin"
    folder.mkdir()
    (folder / "git").write_text(f'#!/bin/sh\necho x >> {log}\n{before}exec {shutil.which("git")} "$@"\n')
    (folder / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return log


def test_a_step_that_the_runner_stops_is_not_blamed_on_the_remote(pair, tmp_path, monkeypatch):
    _, clone = pair
    _counting_git(tmp_path, monkeypatch, 'case "$*" in *" init "*) yes | head -c 5000000; exit;; esac\n')
    state = fetched_state(clone)
    assert state["fetch_problem"] == "the fetch could not be run" and state["branch"] == "main"


def test_the_number_of_git_processes_does_not_grow_with_the_number_of_branches(pair, tmp_path, monkeypatch):
    origin, clone = pair
    log = _counting_git(tmp_path, monkeypatch)
    starts = []
    for count in (2, 30):
        for n in range(count):
            _git(origin, "branch", f"new-{count}-{n}")
        log.write_text("")
        assert fetched_state(clone)["fetch_problem"] is None
        starts.append(len(log.read_text().splitlines()))
    assert starts[0] == starts[1]


def test_updating_the_refs_one_by_one_has_one_time_limit(pair, tmp_path, monkeypatch):
    origin, clone = pair
    _git(origin, "branch", "-D", "gone")
    _git(origin, "branch", "gone/deeper")  # makes the single transaction fail
    for n in range(12):
        _git(origin, "branch", f"new-{n}")
    _counting_git(tmp_path, monkeypatch, 'case "$*" in *update-ref*) sleep 0.4;; esac\n')
    state = fetched_state(clone, timeout=1)
    assert state["fetch_problem"].endswith("could not be updated here")
    assert len(_refs(clone, "refs/remotes/origin")) < 10


def test_with_no_time_left_the_person_is_told_that_the_time_ran_out(pair):
    _, clone = pair
    assert fetched_state(clone, timeout=0)["fetch_problem"] == "the fetch took more than 0 seconds"


def test_once_the_time_is_up_no_further_ref_is_moved(pair, tmp_path, monkeypatch):
    origin, clone = pair
    for n in range(40):
        _git(origin, "branch", f"new-{n}")
    before = _refs(clone, "refs/remotes")
    # the one transaction is stopped at the time limit, so nothing is left for the refs one by one
    _counting_git(tmp_path, monkeypatch, 'case "$*" in *update-ref*--stdin*) sleep 30;; esac\n')
    state = fetched_state(clone, timeout=8)
    assert state["fetch_problem"] == "40 remote branches could not be updated here"
    assert _refs(clone, "refs/remotes") == before


# the real upload-pack, which stops after the start of the pack
_STALLING = '''#!/usr/bin/env python3
import os, subprocess, sys, threading, time
env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
p = subprocess.Popen(["git", "upload-pack", ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
def feed():
    while data := os.read(0, 65536):
        p.stdin.write(data)
        p.stdin.flush()
threading.Thread(target=feed, daemon=True).start()
sent = 0
while data := p.stdout.read1(65536):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    sent += len(data)
    if sent > 300_000:
        time.sleep(60)
'''


def test_a_fetch_that_is_stopped_leaves_nothing_in_the_project(pair, tmp_path, monkeypatch):
    origin, clone = pair
    (origin / "big").write_bytes(os.urandom(3_000_000))
    _git(origin, "add", "big")
    _git(origin, "commit", "-qm", "big")
    _through_ssh(clone, tmp_path, monkeypatch, _STALLING.replace("ORIGIN", repr(str(origin))))
    objects = clone / ".git" / "objects"
    before = sorted(str(p) for p in objects.rglob("*"))
    assert fetched_state(clone, timeout=3)["fetch_problem"] == "the fetch took more than 3 seconds"
    assert sorted(str(p) for p in objects.rglob("*")) == before


def test_a_narrowed_clone_with_a_tracked_branch_gone_still_gets_the_others(pair, tmp_path):
    origin, clone = pair
    _git(clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    _git(origin, "branch", "-D", "gone")  # it has a tracking ref here
    _commit(origin, "two")
    state = fetched_state(clone)
    assert (state["fetch_problem"], state["behind"]) == (None, 1)


def test_a_narrowed_clone_that_tracks_nothing_downloads_nothing(pair):
    origin, clone = pair
    _git(clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/up/main")
    for ref in _refs(clone, "refs/remotes/origin"):
        _git(clone, "update-ref", "--no-deref", "-d", ref)
    _commit(origin, "two")
    new = _git(origin, "rev-parse", "HEAD")
    fetched_state(clone)
    assert subprocess.run(["git", "-C", str(clone), "cat-file", "-e", new], capture_output=True).returncode != 0


def test_a_call_with_the_persons_env_still_carries_the_shared_git_settings(tmp_path):
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    r = gitsafe.run_as_person(["config", "--get", "core.hooksPath"], env, tmp_path, timeout=30, max_output=1000)
    assert r.stdout == "/dev/null\n"
