"""The hook, fsmonitor, signing, diff and fetch settings of a repo start no program through moshpit's git calls. FAKE programs only: each one writes
a marker file. Every test first shows with a plain git call that the config does start the program."""

import os
import stat
import subprocess

import pytest

from moshpit import cli, gitsafe, privacy, template
from moshpit.flow import checks, codemap, gitio, hygiene, plan
from moshpit.gates import approvals, autonomy
from moshpit.gates.errors import GateError
from moshpit.integrations import push, review_post
from tests.conftest import init_repo, run_git

HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-index-change",
         "reference-transaction", "pre-merge-commit", "post-merge")


@pytest.fixture
def made(tmp_path):
    """(repo, marker, program): a repo with two commits, and a fake program that writes the marker when it runs."""
    repo = init_repo(tmp_path / "proj")
    (repo / "README.md").write_text("hello\nmore\n")
    run_git(repo, "commit", "-q", "-am", "second")
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\necho \"$0\" >> '{marker}'\nexit 1\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    return repo, marker, prog


def plain(repo, *args, env=None):
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=env)


def every_call(repo, head=None):
    """One call through each of moshpit's git helpers; a failed git command is fine, a started program is not."""
    head = head or run_git(repo, "rev-parse", "HEAD")
    for call in (
        lambda: gitio.git(repo, "status", "--porcelain", check=False),
        lambda: gitio.git_bytes(repo, "status", "--porcelain"),
        lambda: gitio.git(repo, "show", f"{head}:README.md", check=False),
        lambda: template.git(repo, "status", "--porcelain", check=False),
        lambda: hygiene.scan(str(repo), f"{head}~1", head),
        lambda: codemap.code_map(str(repo), head),
        lambda: approvals._head(str(repo)),
        lambda: autonomy._run(repo, "status", "--porcelain"),
        lambda: review_post.sha_on_remote(repo, head),
        lambda: plan.spec_diff(repo, "README.md"),
        lambda: gitsafe.run(repo, "status", "--porcelain"),
        lambda: push._git(repo, "rev-parse", "--verify", "HEAD"),
    ):
        try:
            call()
        except (subprocess.CalledProcessError, push.PushRefused, GateError):
            pass


def test_fsmonitor_is_not_started(made):
    repo, marker, prog = made
    run_git(repo, "config", "core.fsmonitor", str(prog))
    plain(repo, "status")
    assert marker.exists()
    marker.unlink()
    every_call(repo)
    assert not marker.exists()


def test_no_hook_runs(made, tmp_path):
    repo, marker, prog = made
    for name in HOOKS:
        hook = repo / ".git" / "hooks" / name
        hook.write_text(prog.read_text())
        hook.chmod(0o755)
    plain(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    assert marker.exists()
    marker.unlink()
    (repo / "README.md").write_text("changed\n")
    every_call(repo)
    assert gitio.commit_paths(repo, ["README.md"], "change")
    template.git(repo, *template.identity_args(repo), "commit", "-q", "--allow-empty", "-m", "empty")
    assert not marker.exists()


def git_has_config_hooks():
    out = subprocess.run(["git", "version"], capture_output=True, text=True, check=True).stdout.split()[2]
    return tuple(int(x) for x in out.split(".")[:2]) >= (2, 54)


def add_submodule(tmp_path, repo):
    """A second repo, checked out as the submodule `sm` of `repo`, committed."""
    other = init_repo(tmp_path / "other")
    (other / "f").write_text("one\n")
    run_git(other, "add", "f")
    run_git(other, "commit", "-q", "-m", "f")
    run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "sm")
    run_git(repo, "commit", "-q", "-m", "submodule")
    return repo / "sm"


@pytest.mark.parametrize("name, where", [("fake", "repo"), ("a=b.c d", "repo"), ("fake", "switch named"), ("fake", "submodule"),
                                         (b"\xff", "repo")], ids=["plain", "equals", "switch-named", "submodule", "not-utf8"])
def test_no_hook_of_the_config_runs(made, tmp_path, monkeypatch, name, where):
    repo, marker, prog = made
    monkeypatch.setenv("LC_ALL", "C.UTF-8")  # in this locale a pattern of git does not match a byte that is not UTF-8
    name = os.fsdecode(name)
    target = add_submodule(tmp_path, repo) if where == "submodule" else repo
    run_git(target, "config", f"hook.{name}.command", str(prog))
    for event in HOOKS:
        run_git(target, "config", "--add", f"hook.{name}.event", event)
    if where == "switch named":  # a command named like an event: git then reads that event's switch as a hook's name
        for event in HOOKS:
            run_git(repo, "config", f"hook.{event}.command", "true")
    if git_has_config_hooks():
        plain(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        assert marker.exists()
        marker.unlink()
    if where != "submodule":  # git is kept out of a submodule, so its hooks need no switch
        assert f"--config-env=hook.{name}.enabled=MOSHPIT_OFF" in gitsafe.no_programs(repo)
    (repo / "README.md").write_text("changed\n")
    if where == "submodule":
        (target / "f").write_text("two\n")
    every_call(repo)
    assert gitio.commit_paths(repo, ["README.md"], "change")
    template.git(repo, *template.identity_args(repo), "commit", "-q", "--allow-empty", "-m", "empty")
    assert not marker.exists()


def test_the_options_of_every_call():
    assert privacy.NO_PROGRAMS[::2] == ["-c"] * (len(privacy.NO_PROGRAMS) // 2)
    assert privacy.NO_PROGRAMS[1::2] == [
        "core.fsmonitor=", "core.hooksPath=/dev/null", "gc.auto=0", "maintenance.auto=false", "commit.gpgSign=false",
        "tag.gpgSign=false", "log.showSignature=false", "merge.verifySignatures=false", "gpg.program=/bin/false",
        "gpg.ssh.program=/bin/false", "gpg.x509.program=/bin/false", "diff.submodule=short",
        "diff.ignoreSubmodules=dirty", "submodule.recurse=false"]


def test_no_gpg_program_runs(made):
    repo, marker, prog = made
    tree = run_git(repo, "rev-parse", "HEAD^{tree}")
    signed = (f"tree {tree}\nparent {run_git(repo, 'rev-parse', 'HEAD')}\nauthor t <t@t> 0 +0000\n"
              "committer t <t@t> 0 +0000\ngpgsig -----BEGIN PGP SIGNATURE-----\n FAKE\n -----END PGP SIGNATURE-----\n"
              "\nsigned\n")
    sha = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"], input=signed,
                         capture_output=True, text=True, check=True).stdout.strip()
    run_git(repo, "update-ref", "refs/heads/main", sha)
    for key, value in (("gpg.program", str(prog)), ("commit.gpgSign", "true"), ("tag.gpgSign", "true"),
                       ("log.showSignature", "true"), ("merge.verifySignatures", "true")):
        run_git(repo, "config", key, value)
    plain(repo, "log", "-1")
    assert marker.exists()
    marker.unlink()
    every_call(repo)
    (repo / "README.md").write_text("changed\n")
    assert gitio.commit_paths(repo, ["README.md"], "change")
    gitio.git(repo, "log", "-3", check=False)
    run_git(repo, "branch", "side", sha)
    assert gitio.git(repo, "merge", "side", check=False).returncode == 0
    assert not marker.exists()


@pytest.mark.parametrize("key", ["diff.external", "diff.fake.textconv"])
def test_no_diff_program_runs(made, key):
    repo, marker, prog = made
    (repo / ".git" / "info" / "attributes").write_text("*.md diff=fake\n")
    run_git(repo, "config", key, str(prog))
    plain(repo, "diff", "HEAD~1", "HEAD")
    assert marker.exists()
    marker.unlink()
    every_call(repo)  # spec_diff: the committed file
    (repo / "README.md").write_text("changed\n")
    every_call(repo)  # spec_diff: the uncommitted file
    assert not marker.exists()
    run_git(repo, "config", "diff.trustExitCode", "true")  # git then runs the program for a `--quiet` diff too
    assert gitio.commit_paths(repo, ["README.md"], "change")
    (repo / "new.md").write_text("one version\n")
    run_git(repo, "add", "new.md")
    run_git(repo, "commit", "-q", "-m", "new")
    plan.spec_diff(repo, "new.md")  # spec_diff: a file with one commit
    assert not marker.exists()


@pytest.mark.parametrize("key", ["diff.external", "diff.fake.textconv"])
def test_no_diff_program_of_a_submodule_runs(made, tmp_path, key):
    repo, marker, prog = made
    sub = add_submodule(tmp_path, repo)
    base = run_git(repo, "rev-parse", "HEAD")
    (sub / "f").write_text("two\n")
    run_git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "two")
    run_git(repo, "commit", "-q", "-am", "bump")
    gitdir = repo / ".git" / "modules" / "sm"
    (gitdir / "info" / "attributes").write_text("f diff=fake\n")
    run_git(sub, "config", key, str(prog))
    run_git(repo, "config", "diff.submodule", "diff")
    plain(repo, "diff", "HEAD~1", "HEAD")
    assert marker.exists()
    marker.unlink()
    hygiene.scan(str(repo), base, "HEAD")
    plan.spec_diff(repo, "sm")
    assert not marker.exists()


def missing_blob_setup(repo, prog, store):
    """Make `repo` a partial clone of an ssh remote with a fake ssh program, and delete the blob of HEAD:README.md
    from the object store `store`."""
    blob = run_git(repo, "rev-parse", "HEAD:README.md")
    for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                       ("remote.origin.url", "ssh://example.invalid/r.git"), ("remote.origin.promisor", "true"),
                       ("core.sshCommand", str(prog)), ("protocol.ssh.allow", "always")):
        run_git(repo, "config", key, value)
    (store / blob[:2] / blob[2:]).unlink()
    return blob


def assert_nothing_fetched(repo, marker, blob):
    plain(repo, "cat-file", "blob", blob)
    assert marker.exists()
    marker.unlink()
    every_call(repo)
    gitio.git(repo, "cat-file", "blob", blob, check=False)
    push._git(repo, "cat-file", "blob", blob) if not (repo / ".git/objects/info/alternates").exists() else None
    assert not marker.exists()


def test_a_missing_object_is_not_fetched(made):
    repo, marker, prog = made
    blob = missing_blob_setup(repo, prog, repo / ".git" / "objects")
    assert_nothing_fetched(repo, marker, blob)


def test_a_missing_object_of_an_alternate_is_not_fetched(made, tmp_path):
    repo, marker, prog = made
    borrower = tmp_path / "borrower"
    run_git(tmp_path, "clone", "-q", "--shared", str(repo), str(borrower))
    blob = missing_blob_setup(borrower, prog, repo / ".git" / "objects")
    assert_nothing_fetched(borrower, marker, blob)


@pytest.mark.parametrize("name", ["GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL"])
def test_each_of_the_two_settings_stops_the_fetch_alone(made, name):
    """Older git does not know GIT_NO_LAZY_FETCH, so each setting has to work without the other."""
    repo, marker, prog = made
    blob = missing_blob_setup(repo, prog, repo / ".git" / "objects")
    other = {"GIT_NO_LAZY_FETCH": "GIT_ALLOW_PROTOCOL", "GIT_ALLOW_PROTOCOL": "GIT_NO_LAZY_FETCH"}[name]
    env = {k: v for k, v in privacy.git_env().items() if k != other}
    assert name in env
    plain(repo, "cat-file", "blob", blob, env=env)
    assert not marker.exists()


def test_the_settings_beat_the_callers_environment():
    env = privacy.git_env({**os.environ, "GIT_NO_LAZY_FETCH": "0", "GIT_ALLOW_PROTOCOL": "ssh"})
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_ALLOW_PROTOCOL"] == ""
    fixed = gitsafe.fixed_env("mirror", "/g", "/s")
    assert fixed["GIT_NO_LAZY_FETCH"] == "1"


def test_a_changed_pointer_file_of_a_task_worktree_leads_no_call_of_moshpit_elsewhere(made, tmp_path):
    """A task worktree's `.git` is a one-line file. Point it at another git dir with its own config: moshpit's calls
    take the git dir from the main repo, so that config is never read."""
    repo, marker, prog = made
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    (wt / "new.txt").write_text("x\n")
    run_git(wt, "add", "new.txt")
    run_git(wt, "commit", "-q", "-m", "task work")
    other = init_repo(tmp_path / "other")
    run_git(other, "config", "core.fsmonitor", str(prog))
    (wt / ".git").write_text(f"gitdir: {other / '.git'}\n")
    plain(wt, "status")
    assert marker.exists()
    marker.unlink()
    assert gitsafe.run(repo, "status", "--porcelain", cwd=wt).returncode == 0
    merged = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main"},
                                     {"id": "T-1", "branch": "task/T-1", "worktree_path": str(wt)}, test=None)
    assert merged["ok"]
    every_call(repo)
    assert not marker.exists()


def include_a_hook(repo, tmp_path, prog, where):
    """Give the own config of `repo` a conditional include of a file that defines a hook. Returns (the repo that holds
    the entry, its key)."""
    extra = tmp_path / "conditional.cfg"
    extra.write_text(f'[hook "late"]\n\tcommand = {prog}\n\tevent = post-checkout\n\tevent = reference-transaction\n')
    key = "includeif.onbranch:task/**.path"
    target = add_submodule(tmp_path, repo) if where == "submodule" else repo
    if where == "config.worktree":
        run_git(repo, "config", "extensions.worktreeConfig", "true")
        run_git(repo, "config", "--worktree", key, str(extra))
    elif where == "included file":
        plain_include = repo / ".git" / "plain.cfg"
        run_git(repo, "config", "--file", str(plain_include), key, str(extra))
        run_git(repo, "config", "include.path", "plain.cfg")
    else:
        run_git(target, "config", key, str(extra))
    return target, key


@pytest.mark.parametrize("where", ["config", "config.worktree", "included file"])
def test_a_conditional_include_of_the_own_config_is_refused(made, tmp_path, where):
    repo, marker, prog = made
    gitio.git(repo, "status", "--porcelain")  # the same repo is served before the entry is added
    _, key = include_a_hook(repo, tmp_path, prog, where)
    before = run_git(repo, "config", "--list", "--show-origin")
    for call in (lambda: gitio.git(repo, "status", "--porcelain", check=False),
                 lambda: gitsafe.run(repo, "worktree", "add", "-q", "-b", "task/T-1", str(tmp_path / "wt"))):
        with pytest.raises(GateError) as refused:
            call()
        text = refused.value.message
        assert refused.value.code == "GIT_CONDITIONAL_INCLUDE"
        assert key in text and "--unset-all" in text and str(tmp_path) not in text
        assert ("git -C sm config" in text) == (where == "submodule")
    assert not marker.exists() and not (tmp_path / "wt").exists()
    assert run_git(repo, "config", "--list", "--show-origin") == before  # nothing was changed for the user


def test_a_conditional_include_of_the_users_config_is_left_alone(made, tmp_path, monkeypatch):
    repo, _, _ = made
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text('[includeIf "gitdir:~/work/"]\n\tpath = ~/work.cfg\n')
    monkeypatch.setenv("HOME", str(home))
    listed = gitio.git(repo, "config", "--list", "--show-scope").stdout
    assert "includeif." not in listed  # the user's config is neither refused nor read
    assert gitio.git(repo, "status", "--porcelain", check=False).returncode == 0


@pytest.mark.parametrize("path", ["plain.cfg", "absolute"])
def test_a_plain_include_reads_the_same_in_a_new_worktree(made, tmp_path, path):
    repo, marker, prog = made
    included = repo / ".git" / "plain.cfg" if path == "plain.cfg" else tmp_path / "plain.cfg"
    run_git(repo, "config", "--file", str(included), "hook.fake.command", str(prog))
    run_git(repo, "config", "--file", str(included), "hook.fake.event", "post-checkout")
    run_git(repo, "config", "include.path", path if path == "plain.cfg" else str(included))
    in_main = gitsafe.pinned(repo)[0]
    assert "--config-env=hook.fake.enabled=MOSHPIT_OFF" in in_main
    gitsafe.run(repo, "worktree", "add", "-q", "-b", "task/T-1", str(tmp_path / "wt"), check=True)
    assert gitsafe.pinned(repo, tmp_path / "wt")[0] == in_main
    assert not marker.exists()


def test_init_names_the_entry_and_writes_nothing(made, tmp_path, capsys):
    repo, marker, prog = made
    _, key = include_a_hook(repo, tmp_path, prog, "config")
    head = (repo / ".git" / "HEAD").read_text()
    assert cli.main(["init", str(repo), "--db", str(tmp_path / "state" / "db.sqlite")]) != 0
    err = capsys.readouterr().err
    assert key in err and "--unset-all" in err and "GateError" not in err
    assert not (repo / ".moshpit").exists() and (repo / ".git" / "HEAD").read_text() == head
