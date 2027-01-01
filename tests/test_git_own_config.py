"""What a project's own git config, or a submodule's, may name: no filter or merge driver but git-lfs, and no include
of a file of the project. FAKE programs only: each one writes a marker file."""

import os
import shlex
import re
import shutil
from pathlib import Path

import pytest

from moshpit import gitsafe
from moshpit.flow import earlier, gitio
from moshpit.gates.errors import GateError
from moshpit.template import write_template
from tests.conftest import init_repo, run_git
from tests.test_git_starts_no_program import every_call, made, plain  # noqa: F401

LFS = {"filter.lfs.clean": "git-lfs clean -- %f", "filter.lfs.smudge": "git-lfs smudge -- %f",
       "filter.lfs.process": "git-lfs filter-process", "filter.other.smudge": "git-lfs smudge --skip -- %f",
       "filter.other.process": "git-lfs filter-process --skip"}


def refused(repo, key):
    with pytest.raises(GateError) as error:
        gitio.git(repo, "rev-parse", "HEAD")
    assert error.value.code == "GIT_CONFIG_REFUSED" and f"`{key}`" in error.value.message
    message = error.value.message
    if key.startswith("filter."):  # no command and no new home: removing or moving a filter that encrypts leaks
        assert message.startswith("moshpit does not support a project with this filter")
        assert ("Only if the filter does not protect secrets: take it out of the attributes file, then remove its "
                "entries from the project's git config.") in message
        assert "--unset-all" not in message and "--global" not in message
    else:
        assert f"--unset-all {key}" in message
    return message


@pytest.mark.parametrize("key,value", [
    ("filter.x.clean", None), ("filter.x.smudge", None), ("filter.x.process", None), ("merge.x.driver", None),
    ("filter.lfs.clean", "git-lfs clean -- %f; true"), ("include.path", "../inc.cfg"), ("include.path", "{repo}/inc.cfg"),
    ("include.path", "worktrees/T-1/inc.cfg"), ("include.path", "{repo}/away/inc.cfg"),
    ("include.path", "modules/inc.cfg"), ("include.path", "info/inc.cfg"), ("include.path", "{tmp}/back/inc.cfg"),
    ("include.path", "~/proj/inc.cfg"), ("include.path", "%(prefix)/inc.cfg"), ("lfs.extension.x.clean", None),
    ("lfs.extension.x.smudge", None), ("lfs.customtransfer.x.path", None), ("lfs.standalonetransferagent", None)])
def test_an_entry_of_the_own_config_is_refused(made, tmp_path, monkeypatch, key, value):  # noqa: F811
    repo, marker, prog = made
    head = run_git(repo, "rev-parse", "HEAD")
    (repo / "away").symlink_to(tmp_path)  # a link among the project's files: it can be pointed elsewhere later
    (tmp_path / "back").symlink_to(repo)  # and one from outside into them
    monkeypatch.setenv("HOME", str(tmp_path))
    value = (value or str(prog)).replace("{repo}", str(repo)).replace("{tmp}", str(tmp_path))
    run_git(repo, "config", key, value)
    message = refused(repo, key)
    assert "your own git config" not in message  # moshpit does not read it, so that is no place to keep a setting
    if key == "include.path":
        assert f"--fixed-value --unset-all include.path {shlex.quote(value)}" in message
    elif key.startswith("merge."):
        assert "normal merge" in message and "--global" not in message and "encrypt" not in message
    every_call(repo, head)
    assert not marker.exists()


@pytest.fixture
def lfs(tmp_path, monkeypatch):
    """A fake program named git-lfs on PATH, which writes a marker and passes its input on."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git-lfs").write_text(f"#!/bin/sh\necho \"$1\" >> '{tmp_path / 'lfs-ran'}'\ncat\n")
    (bin_dir / "git-lfs").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "lfs-ran"


def test_the_standard_git_lfs_commands_are_accepted(made, lfs):  # noqa: F811
    repo = made[0]
    for key, value in LFS.items():
        run_git(repo, "config", key, value)
    gitsafe.no_programs(repo)
    # A name that no config of the machine defines; the fake speaks no long-running protocol, so no `process`.
    run_git(repo, "config", "filter.own.clean", LFS["filter.lfs.clean"])
    (repo / ".git" / "info" / "attributes").write_text("*.bin filter=own\n")
    (repo / "a.bin").write_text("data\n")
    assert gitio.commit_paths(repo, ["a.bin"], "add")
    assert "clean" in lfs.read_text()


def users_config(tmp_path, monkeypatch, text):
    """The user's own git config, found through HOME: moshpit's calls drop every GIT_CONFIG_* variable."""
    (tmp_path / "userhome").mkdir()
    (tmp_path / "userhome" / ".gitconfig").write_text(text)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)


def test_the_users_own_config_is_left_alone(made, tmp_path, monkeypatch):  # noqa: F811
    repo, _, prog = made
    users_config(tmp_path, monkeypatch, f'[filter "x"]\n\tclean = {prog}\n[merge "x"]\n\tdriver = {prog}\n')
    listed = gitio.git(repo, "config", "--list", "--show-scope").stdout  # neither refused nor read
    assert "filter.x" not in listed and "merge.x" not in listed


@pytest.fixture
def submodule(made, tmp_path):  # noqa: F811
    """(repo, marker, program): `made` with a checked-out submodule `sm`, whose attributes send every file through the
    filter `x`, a branch `other` with one more file, and settings that ask git to look into the submodule."""
    repo, marker, prog = made
    prog.write_text(f"#!/bin/sh\necho \"$0\" >> '{marker}'\ncat\n")
    source = init_repo(tmp_path / "source")
    run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sm")
    run_git(repo, "config", "-f", ".gitmodules", "submodule.sm.ignore", "none")
    run_git(repo, "config", "submodule.sm.ignore", "none")
    run_git(repo, "add", ".gitmodules")
    run_git(repo, "commit", "-q", "-m", "sm")
    run_git(repo, "checkout", "-q", "-b", "other")
    (repo / "new").write_text("n\n")
    run_git(repo, "add", "new")
    run_git(repo, "commit", "-q", "-m", "new")
    run_git(repo, "checkout", "-q", "main")
    (repo / ".git" / "modules" / "sm" / "info" / "attributes").write_text("* filter=x\n")
    return repo, marker, prog


ID = ("-c", "user.name=t", "-c", "user.email=t@t")
CALLS = {  # the calls that look into a submodule in plain git and have no switch of their own
    "status": ("status", "--porcelain"),
    "commit with nothing": (*ID, "commit", "-m", "x"),
    "merge": (*ID, "merge", "--no-ff", "-m", "x", "other"),
    "worktree add": ("worktree", "add", "-q", "--detach", "../wt", "main"),
}
NONE = b"\tignore = none\n"


def touch(repo, at="sm"):
    """A file of the submodule with a new time and the same size: git reads it again, through the filter."""
    when = int.from_bytes(os.urandom(3))
    os.utime(repo / at / "README.md", (when, when))


def never_entered(repo, marker, prog, calls=CALLS, proof=True):
    """The submodule's filter is the planted program. Plain git starts it; no call of moshpit's does."""
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    if proof:
        touch(repo)
        plain(repo, "status")
        assert marker.exists()
        marker.unlink()
    for call in calls.values():
        touch(repo)
        gitsafe.run(repo, *call)
        assert not marker.exists(), call


def gitmodules(repo, *sections):
    """Write `.gitmodules` anew: one section per (name, settings), each for the path `sm`."""
    (repo / ".gitmodules").write_bytes(b"".join(b'[submodule "%s"]\n\tpath = sm\n\turl = x\n%s' % pair
                                                for pair in sections))


NAMES = {"equals and dots": b"a=b.c=d", "spaces and quotes": b"a b \\\"q\\\" 'r'", "not UTF-8": b"\xfe\xfd",
         "tab and backslash": b"a\tb\\\\c"}


@pytest.mark.parametrize("name", NAMES.values(), ids=NAMES)
def test_a_submodule_is_not_entered_whatever_its_name(submodule, name):
    repo, marker, prog = submodule
    run_git(repo, "config", "--remove-section", "submodule.sm")
    gitmodules(repo, (name, NONE))
    run_git(repo, "commit", "-q", "-am", "name")
    never_entered(repo, marker, prog)


@pytest.mark.parametrize("where", ["config", "worktree file", "index", "HEAD", "user's config", "two names",
                                   "no .gitmodules line", "work tree elsewhere"])
def test_a_submodule_is_not_entered_wherever_it_is_named(submodule, tmp_path, monkeypatch, where):
    repo, marker, prog = submodule
    if where != "config":
        run_git(repo, "config", "--remove-section", "submodule.sm")
    if where in ("config", "user's config"):  # `.gitmodules` gives the name, only the config the setting
        gitmodules(repo, (b"sm", b""))
        run_git(repo, "commit", "-q", "-am", "plain")
    if where == "index":  # a name that neither HEAD nor a file has
        gitmodules(repo, (b"staged", NONE))
        run_git(repo, "add", ".gitmodules")
        (repo / ".gitmodules").unlink()
    if where == "HEAD":
        run_git(repo, "rm", "-q", "--cached", ".gitmodules")
        (repo / ".gitmodules").unlink()
    if where == "no .gitmodules line":
        run_git(repo, "rm", "-q", "-f", ".gitmodules")
        run_git(repo, "commit", "-q", "-m", "gone")
    if where == "user's config":
        users_config(tmp_path, monkeypatch, '[submodule "sm"]\n\tignore = none\n')
    if where == "two names":
        gitmodules(repo, (b"one", NONE), (b"two", NONE))
        run_git(repo, "commit", "-q", "-am", "two")
    if where == "work tree elsewhere":
        shutil.copytree(repo / "sm", tmp_path / "moved", ignore=shutil.ignore_patterns(".git"))
        run_git(repo / "sm", "config", "core.worktree", str(tmp_path / "moved"))
    never_entered(repo, marker, prog, proof=where != "work tree elsewhere")


def test_a_name_git_cannot_read_starts_nothing(submodule):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    gitmodules(repo, (b"a\nb", NONE))
    touch(repo)
    for call in CALLS.values():
        gitsafe.run(repo, *call)
    assert not marker.exists()


@pytest.mark.parametrize("where,line", [("index", b"[broken\n"), ("HEAD", b"[broken\n"), ("index", b"[submodule \"\xff\"]\n")],
                         ids=["index", "HEAD", "byte 0xFF, in a name"])
def test_a_gitmodules_git_cannot_list_is_refused(submodule, where, line):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    run_git(repo, "config", "--remove-section", "submodule.sm")
    gitmodules(repo, (b"sm", NONE))
    with (repo / ".gitmodules").open("ab") as file:  # git keeps the names above the broken line
        file.write(line)
    blob = run_git(repo, "hash-object", "-w", ".gitmodules")
    run_git(repo, "update-index", "--cacheinfo", f"100644,{blob},.gitmodules")
    if where == "HEAD":
        tree = run_git(repo, "write-tree")
        run_git(repo, "update-ref", "HEAD", run_git(repo, *ID, "commit-tree", tree, "-p", "HEAD", "-m", "broken"))
        run_git(repo, "update-index", "--force-remove", ".gitmodules")
    (repo / ".gitmodules").unlink()
    touch(repo)
    for call in CALLS.values():
        with pytest.raises(GateError) as error:
            gitsafe.run(repo, *call)
        assert error.value.code == "GIT_CONFIG_REFUSED" and ".gitmodules" in error.value.message
    assert not marker.exists()


@pytest.mark.parametrize("merge", ["--no-ff", "--ff-only", "conflict"])
def test_a_name_that_only_the_merged_branch_has_is_not_entered(submodule, merge):
    repo, marker, prog = submodule
    run_git(repo, "checkout", "-q", "-b", "renamed", "main")
    gitmodules(repo, (b"new", NONE))
    (repo / "README.md").write_text("theirs\n")
    run_git(repo, "commit", "-q", "-am", "renamed")
    run_git(repo, "checkout", "-q", "main")
    if merge == "conflict":
        (repo / "README.md").write_text("ours\n")
        run_git(repo, "commit", "-q", "-m", "ours", "--", "README.md")
    how = "--no-ff" if merge == "conflict" else merge
    never_entered(repo, marker, prog, {"merge": (*ID, "merge", how, "-m", "x", "renamed"), "status": CALLS["status"],
                                       "abort": ("merge", "--abort")}, proof=False)


@pytest.mark.parametrize("call", [("status", "--porcelain"), ("diff", "HEAD"), ("diff", "--name-only")])
def test_status_and_diff_stay_out_by_their_own_switch(submodule, monkeypatch, call):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    monkeypatch.setattr(gitsafe, "_ignore_names", lambda *args: set())
    touch(repo)
    gitio.git(repo, *call)
    gitio.git_bytes(repo, *call)
    assert not marker.exists()


def test_a_submodule_of_a_task_worktree_is_not_entered(submodule):
    repo, marker, prog = submodule
    work = task_worktree(repo)
    run_git(work, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    run_git(work / "sm", "config", "filter.x.clean", str(prog))
    (repo / ".git" / "worktrees" / "T-1" / "modules" / "sm" / "info" / "attributes").write_text("* filter=x\n")
    touch(work)
    gitsafe.run(repo, "status", "--porcelain", cwd=work)
    assert not marker.exists()


@pytest.mark.parametrize("names", [[b"n%d" % i for i in range(3)], [b"n" * 100_001]], ids=["many", "long"])
def test_too_many_submodule_names_are_refused(made, monkeypatch, names):  # noqa: F811
    repo = made[0]
    monkeypatch.setattr(gitsafe, "MAX_SUBMODULE_NAMES", 2)
    gitmodules(repo, *((name, NONE) for name in names))
    with pytest.raises(GateError) as error:
        gitsafe.no_programs(repo)
    assert error.value.code == "GIT_CONFIG_REFUSED" and "submodule names" in error.value.message


@pytest.mark.parametrize("path", ["sm", ".", "vendor", "sm/README.md", "-A"])
def test_an_add_that_would_enter_a_submodule_does_not(submodule, path):
    repo, marker, prog = submodule
    at = "sm"
    if path == "vendor":  # a folder above the submodule
        (repo / "vendor").mkdir()
        run_git(repo, "mv", "sm", "vendor/sm")
        run_git(repo, "commit", "-q", "-m", "moved")
        at = "vendor/sm"
    run_git(repo / at, "config", "filter.x.clean", str(prog))
    touch(repo, at)
    with pytest.raises(GateError):
        gitio.commit_paths(repo, [path], "x")
    assert not marker.exists()


def test_init_does_not_add_a_submodule(submodule):
    repo, marker, prog = submodule
    run_git(repo, "mv", "sm", ".gitignore")  # one of the two paths `moshpit init` adds
    run_git(repo, "commit", "-q", "-m", "moved")
    run_git(repo / ".gitignore", "config", "filter.x.clean", str(prog))
    touch(repo, ".gitignore")
    with pytest.raises(GateError):
        write_template(repo, "p")
    assert not marker.exists()


def test_a_path_next_to_a_submodule_is_added(submodule):
    repo, marker, prog = submodule
    run_git(repo / "sm", "config", "filter.x.clean", str(prog))
    (repo / "dir").mkdir()
    (repo / "dir" / "f").write_text("f\n")
    inner = init_repo(repo / "dir" / "own")  # a repo of its own that is not yet listed
    run_git(inner, "config", "filter.x.clean", str(prog))
    (inner / ".git" / "info" / "attributes").write_text("* filter=x\n")
    (inner / "README.md").write_text("changed\n")
    touch(repo)
    assert gitio.commit_paths(repo, ["dir"], "add")
    assert not marker.exists()


def test_a_new_commit_of_a_submodule_shows_and_merges(submodule):
    repo, _, _ = submodule
    run_git(repo, "checkout", "-q", "-b", "bump", "main")
    run_git(repo / "sm", "commit", "-q", "--allow-empty", "-m", "newer")
    newer = run_git(repo / "sm", "rev-parse", "HEAD")
    assert "sm" in gitio.git(repo, "status", "--porcelain").stdout
    assert "sm" in gitio.git(repo, "diff", "--name-only").stdout
    run_git(repo, "commit", "-q", "-m", "bump", "--", "sm")
    run_git(repo, "checkout", "-q", "main")
    assert "sm" in gitio.git(repo, "diff", "--name-only", "main...bump").stdout
    gitio.git(repo, *ID, "merge", "--no-ff", "-m", "x", "bump")
    assert run_git(repo, "rev-parse", "HEAD:sm") == newer


def task_worktree(repo):
    work = repo / ".worktrees" / "T-1"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(work), "main")
    return work


@pytest.mark.parametrize("where", ["include of a file of the project", "config.worktree"])
def test_a_call_in_a_task_worktree_checks_it_against_the_project(made, where):  # noqa: F811
    repo, _, prog = made
    work = task_worktree(repo)
    if where == "config.worktree":
        run_git(repo, "config", "extensions.worktreeConfig", "true")
        run_git(work, "config", "--worktree", "filter.x.clean", str(prog))
    else:
        run_git(repo, "config", "include.path", str(repo / "inc.cfg"))
    with pytest.raises(GateError) as error:
        gitsafe.run(repo, "status", "--porcelain", cwd=work)
    folder = "in the folder `.worktrees/T-1`" if where == "config.worktree" else "git -C .worktrees/T-1 config"
    assert error.value.code == "GIT_CONFIG_REFUSED" and folder in error.value.message


@pytest.mark.parametrize("where", ["the project's config", "the user's config"])
def test_merges_and_an_abort_keep_the_edits_of_a_submodule(submodule, tmp_path, monkeypatch, where):
    repo, _, _ = submodule
    if where == "the user's config":
        users_config(tmp_path, monkeypatch, "[submodule]\n\trecurse = true\n")
    else:
        run_git(repo, "config", "submodule.recurse", "true")
    run_git(repo, "checkout", "-q", "-b", "side", "main")
    (repo / "README.md").write_text("one\n")
    run_git(repo, "commit", "-q", "-m", "side", "--", "README.md")
    run_git(repo, "checkout", "-q", "main")
    (repo / "sm" / "README.md").write_text("mine\n")
    merge = ("-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m", "x")
    assert gitio.git(repo, *merge, "other", check=False).returncode == 0
    (repo / "README.md").write_text("two\n")
    run_git(repo, "commit", "-q", "-m", "main", "--", "README.md")
    assert gitio.git(repo, *merge, "side", check=False).returncode
    assert (repo / "sm" / "README.md").read_text() == "mine\n"
    gitio.git(repo, "merge", "--abort")
    assert (repo / "sm" / "README.md").read_text() == "mine\n"


def test_new_tests_put_in_place_keep_the_edits_of_a_submodule(submodule):
    repo, _, _ = submodule
    run_git(repo, "config", "submodule.recurse", "true")
    folder = repo / "tests" / "acceptance" / "R-0"
    folder.mkdir(parents=True)
    (folder / "test_a.py").write_text("old\n")
    run_git(repo, "add", "tests")
    run_git(repo, "commit", "-q", "-m", "old test")
    run_git(repo, "checkout", "-q", "-b", "newer", "main")
    (folder / "test_a.py").write_text("new\n")
    run_git(repo, "commit", "-q", "-m", "new test", "--", "tests")
    newer = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "-q", "main")
    (repo / "sm" / "README.md").write_text("mine\n")
    earlier.overlay(lambda *args: gitsafe.run(repo, *args, cwd=repo), [("tests/acceptance/R-0", newer)])
    assert (folder / "test_a.py").read_text() == "new\n"
    assert (repo / "sm" / "README.md").read_text() == "mine\n"


def test_no_host_call_swaps_the_files_of_the_work_tree():
    """moshpit has no host call that swaps the files of a work tree, `.gitmodules` among them. A new one needs its own
    check of what it does with submodules. `git lfs checkout` writes only the files whose blob is an LFS pointer, never
    a submodule, and runs in the sandbox. flow/pictures.py checks out only into a new folder with a git dir of its
    own, so no submodule, filter or hook of the project is in reach (tests/test_pictures.py shows it). flow/earlier.py
    checks out one acceptance test folder, by path, in a scratch tree: see the test above."""
    swap = re.compile(r"""["'](checkout|switch|stash|restore|cherry-pick|rebase|pull|revert|am|apply)["']""")
    src = Path(gitsafe.__file__).parent
    # pictures.py: the name of its temp folder, and a checkout through its `git`, which is on the git dir it made
    own_folder = {src / "flow" / "pictures.py": ('folder / "checkout"', 'git(*gitsafe.NO_LFS_FILTER, "checkout"')}

    def left(path):
        text = path.read_text(encoding="utf-8").replace('lfs("checkout")', "")
        for form in own_folder.get(path, ()):
            text = text.replace(form, "")
        return text

    found = [path.name for path in src.rglob("*.py") if "workers" not in path.parts and swap.search(left(path))]
    assert found == ["earlier.py"]


def test_a_user_config_that_git_cannot_read_does_not_hide_the_projects_own(made, tmp_path, monkeypatch):  # noqa: F811
    """One listing serves the user's entries and the project's. When the user's file breaks it, the project's entries are
    read without that file and still checked."""
    repo, _, prog = made
    run_git(repo, "config", "filter.x.clean", str(prog))
    home = tmp_path / "broken-home"
    home.mkdir()
    (home / ".gitconfig").write_text("[broken\n")
    monkeypatch.setenv("HOME", str(home))
    refused(repo, "filter.x.clean")


@pytest.mark.parametrize("link", [False, True], ids=["plain folder", "a .git link that leads nowhere"])
def test_committed_gitmodules_count_when_git_runs_below_the_top_of_its_tree(tmp_path, link):
    """The committed `.gitmodules` is at the top of the tree, wherever in the tree git runs."""
    repo = init_repo(tmp_path / "proj")
    (repo / ".gitmodules").write_text('[submodule "kept"]\n\tignore = none\n')
    (repo / "sub").mkdir()
    (repo / "sub" / "file").write_text("x\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "modules")
    (repo / ".gitmodules").unlink()
    if link:
        (repo / "sub" / ".git").symlink_to(tmp_path / "nothing")
    assert "--config-env=submodule.kept.ignore=MOSHPIT_DIRTY" in gitsafe.no_programs(repo / "sub")


def test_committed_gitmodules_count_before_the_first_commit(tmp_path):
    """Git cannot tell about HEAD here: what is only in the index is still read."""
    repo = tmp_path / "new"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / ".gitmodules").write_text('[submodule "kept"]\n\tignore = none\n')
    run_git(repo, "add", ".gitmodules")
    (repo / ".gitmodules").unlink()
    assert "--config-env=submodule.kept.ignore=MOSHPIT_DIRTY" in gitsafe.no_programs(repo)


def test_a_hook_of_the_users_own_config_adds_nothing_to_a_call(made, tmp_path, monkeypatch):  # noqa: F811
    """Git does not read the user's config on a call, so nothing of it needs a switch-off."""
    repo = made[0]
    (tmp_path / ".gitconfig").write_text('[hook "mine"]\n\tevent = pre-commit\n\tcommand = true\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    assert not [option for option in gitsafe.no_programs(repo) if "hook.mine" in option]


@pytest.mark.parametrize("layout", ["folder", "task folder"])
@pytest.mark.parametrize("bare", ["all", "explicit"])
def test_the_users_settings_do_not_change_which_entries_are_checked(made, tmp_path, monkeypatch, bare, layout):  # noqa: F811
    """A folder with the git data at its top: its own entries count, whatever the user's config says about such folders."""
    repo, marker, prog = made
    if layout == "folder":
        folder, config = tmp_path / "folder", "config"
        shutil.copytree(repo / ".git", folder)
    else:  # the git data at the top of a task folder, in place of its `.git` file
        folder, config = repo / ".worktrees" / "T-1", "config.worktree"
        run_git(repo, "config", "extensions.worktreeConfig", "true")
        run_git(repo, "worktree", "add", "-q", "-b", "task", str(folder))
        (folder / ".git").unlink()
        shutil.copytree(repo / ".git", folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("worktrees"))
    run_git(repo, "config", "--file", str(folder / config), "filter.x.clean", str(prog))
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f"[safe]\n\tbareRepository = {bare}\n")
    monkeypatch.setenv("HOME", str(home))
    refused(folder, "filter.x.clean")
    assert not marker.exists()
