"""`moshpit init` on a repo whose branch is not main."""

import sqlite3
import subprocess

import pytest

from moshpit import db
from moshpit.cli import main
from tests.conftest import run_git

REFUSAL = "moshpit init needs a repo with at least one commit on a branch; make a first commit, then run init again"
COMMIT = ("-c", "user.name=x", "-c", "user.email=x@example.com")


def _new_repo(path, branch):
    path = path.parent.parent / f"{path.parent.name}-repo"  # beside tmp_path: init refuses a folder around the db
    path.mkdir()
    run_git(path, "init", "-q", "-b", branch)
    return path


def _commit(path, msg="first"):
    (path / "f.txt").write_text(msg)
    run_git(path, "add", ".")
    subprocess.run(["git", "-C", str(path), *COMMIT, "commit", "-q", "-m", msg], check=True)


def _log(path):
    r = subprocess.run(["git", "-C", str(path), "log", "--format=%s", "--all"], capture_output=True, text=True)
    return r.stdout.splitlines() if r.returncode == 0 else []


def _branch_row(dbp):
    return db.connect(dbp).execute("SELECT main_branch FROM project").fetchone()["main_branch"]


def test_repo_on_master_registers_with_master(tmp_path, capsys):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    out = capsys.readouterr().out
    assert f"wrote {repo / '.moshpit'}" in out and "registered" in out
    assert _branch_row(dbp) == "master"
    assert 'main_branch: "master"' in (repo / ".moshpit" / "project.yaml").read_text()
    assert "Add moshpit project definition" in _log(repo)


def test_repo_on_a_slash_branch_registers_with_it(tmp_path):
    repo = _new_repo(tmp_path / "r", "release/v1")
    _commit(repo)
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert _branch_row(dbp) == "release/v1"


def test_main_wins_when_head_is_on_another_branch(tmp_path):
    repo = _new_repo(tmp_path / "r", "main")
    _commit(repo)
    run_git(repo, "checkout", "-q", "-b", "master")
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert _branch_row(dbp) == "main"
    assert 'main_branch: "main"' in (repo / ".moshpit" / "project.yaml").read_text()


def test_repo_on_main_is_unchanged(repo, tmp_path):
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert _branch_row(dbp) == "main"


def test_detached_head_is_refused_and_nothing_is_written(tmp_path, capsys):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    run_git(repo, "checkout", "-q", "--detach")
    before, dbp = _log(repo), tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 2
    cap = capsys.readouterr()
    assert cap.err.strip() == f"error: {REFUSAL}" and "wrote" not in cap.out
    assert not (repo / ".moshpit").exists() and not (repo / ".gitignore").exists() and not dbp.exists()
    assert _log(repo) == before


def test_repo_without_a_commit_is_refused_and_nothing_is_written(tmp_path, capsys):
    repo = _new_repo(tmp_path / "r", "master")
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 2
    cap = capsys.readouterr()
    assert cap.err.strip() == f"error: {REFUSAL}" and "wrote" not in cap.out
    assert not (repo / ".moshpit").exists() and not (repo / ".gitignore").exists() and not dbp.exists()
    assert _log(repo) == []


@pytest.mark.parametrize("name", ["-x", "a'b", "a#b", "a$b", "a;b", "a&b", 'a"b', "a{b", "é", "a%b", "a@b"])
def test_hostile_branch_name_is_refused_and_nothing_is_written(tmp_path, capsys, name):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    # a branch name git accepts but the name rules do not: make it with update-ref, then point HEAD at it
    run_git(repo, "update-ref", f"refs/heads/{name}", "HEAD")
    run_git(repo, "symbolic-ref", "HEAD", f"refs/heads/{name}")
    before, dbp = _log(repo), tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 2
    cap = capsys.readouterr()
    assert cap.err.strip() == ("error: moshpit init cannot use this branch name; each part between slashes and dots "
                               "must start with a letter or digit, and may hold letters, digits, _ and -")
    assert "wrote" not in cap.out
    assert not (repo / ".moshpit").exists() and not dbp.exists()
    assert _log(repo) == before


def test_registration_failure_is_said_plainly_with_a_hint(tmp_path, capsys):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    # the state the old bug left behind: .moshpit committed on master with main_branch: main
    from moshpit.template import write_template
    write_template(repo, "r")
    capsys.readouterr()
    assert main(["init", str(repo), "--db", str(tmp_path / "c.db")]) == 2
    cap = capsys.readouterr()
    assert "is not a branch of this repository" in cap.err
    assert "set main_branch in .moshpit/project.yaml to your branch name, commit it, then run init again" in cap.err
    assert "wrote" not in cap.out


def test_wrote_is_not_printed_when_registration_fails(tmp_path, capsys, monkeypatch):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    from moshpit import cli
    from moshpit.loader import LoadError

    def boom(conn, path):
        raise LoadError(["gates.yaml: broken"])
    monkeypatch.setattr(cli, "sync_project", boom)
    assert main(["init", str(repo), "--db", str(tmp_path / "c.db")]) == 2
    cap = capsys.readouterr()
    assert "wrote" not in cap.out
    assert "wrote and committed .moshpit/ but registration failed" in cap.err
    assert "gates.yaml: broken" in cap.err


def test_any_error_after_the_commit_says_what_was_left(tmp_path, capsys, monkeypatch):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    from moshpit import cli
    from moshpit.sync import ProjectExists

    def boom(conn, path):
        raise ProjectExists("a project with this folder exists")
    monkeypatch.setattr(cli, "sync_project", boom)
    assert main(["init", str(repo), "--db", str(tmp_path / "c.db")]) == 1
    cap = capsys.readouterr()
    assert "wrote" not in cap.out
    assert "wrote and committed .moshpit/ but registration failed" in cap.err
    assert "error: a project with this folder exists" in cap.err
    assert "Add moshpit project definition" in _log(repo)


@pytest.mark.parametrize("name", ["yes", "no", "on", "off", "12", "1.0", "null", "2024-01-01", "1e3", "0x10"])
def test_a_branch_name_that_yaml_would_retype_is_kept_as_text(tmp_path, name):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    run_git(repo, "update-ref", f"refs/heads/{name}", "HEAD")
    run_git(repo, "symbolic-ref", "HEAD", f"refs/heads/{name}")
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert _branch_row(dbp) == name


def test_a_200_character_branch_name_works_end_to_end(tmp_path):
    name = "a" * 200
    repo = _new_repo(tmp_path / "r", name)
    _commit(repo)
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert _branch_row(dbp) == name


@pytest.mark.parametrize("exc", [RuntimeError("boom"), sqlite3.OperationalError("disk I/O error")])
def test_an_unexpected_error_after_the_commit_says_what_was_left(tmp_path, capsys, monkeypatch, exc):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    from moshpit import cli

    def boom(conn, path):
        raise exc
    monkeypatch.setattr(cli, "sync_project", boom)
    assert main(["init", str(repo), "--db", str(tmp_path / "c.db")]) == 1
    cap = capsys.readouterr()
    assert "wrote" not in cap.out
    err = cap.err.splitlines()
    assert err[0] == "wrote and committed .moshpit/ but registration failed"
    assert err[1] == f"error: {type(exc).__name__}: {exc}"
    assert "Add moshpit project definition" in _log(repo)


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_commit_says_the_files_are_written_but_not_committed(tmp_path, capsys):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    hooks = repo.parent / (repo.name + "-hooks")  # a hook that refuses the commit; set for this tmp repo only
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    run_git(repo, "config", "core.hooksPath", str(hooks))
    before, dbp = _log(repo), tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 1
    cap = capsys.readouterr()
    assert cap.err.strip() == ("error: .moshpit/ and .gitignore were written but not committed; commit them yourself, "
                               "or remove .moshpit/ and run init again")
    assert "wrote" not in cap.out and str(tmp_path) not in cap.err
    assert (repo / ".moshpit" / "project.yaml").exists() and not dbp.exists()
    assert _log(repo) == before


@pytest.mark.usefixtures("repo_hooks_run")
def test_write_template_names_a_failed_commit_without_a_path(tmp_path):
    from moshpit.template import CommitFailed, write_template
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    hooks = repo.parent / (repo.name + "-hooks")
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    run_git(repo, "config", "core.hooksPath", str(hooks))
    with pytest.raises(CommitFailed) as e:
        write_template(repo, "r")
    assert str(e.value) == (".moshpit/ and .gitignore were written but not committed; commit them yourself, "
                            "or remove .moshpit/ and run init again")
    assert (repo / ".moshpit" / "project.yaml").exists()


def test_commit_failed_is_not_a_template_error():
    """api.py turns a TemplateError into a 409; a failed commit must stay outside that class."""
    from moshpit.template import CommitFailed, TemplateError
    assert issubclass(CommitFailed, Exception) and not issubclass(CommitFailed, TemplateError)


def test_cli_does_not_import_subprocess():
    """The process-import guard has no exception for cli.py: git runs only in template.py."""
    import moshpit.cli as cli
    assert not hasattr(cli, "subprocess")


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_after_the_commit_is_not_swallowed(tmp_path, monkeypatch, exc):
    repo = _new_repo(tmp_path / "r", "master")
    _commit(repo)
    from moshpit import cli

    def boom(conn, path):
        raise exc()
    monkeypatch.setattr(cli, "sync_project", boom)
    with pytest.raises(exc):
        main(["init", str(repo), "--db", str(tmp_path / "c.db")])


@pytest.mark.parametrize("name", ["-x", "a..b", "a.lock", "a'b", "a b", "a~b", "é", "", "@{x}"])
def test_branch_name_rules_refuse_each_of_these(tmp_path, name):
    from moshpit.template import NoBranch, check_branch_name
    repo = _new_repo(tmp_path / "r", "master")
    with pytest.raises(NoBranch):
        check_branch_name(repo, name)


@pytest.mark.parametrize("name", ["master", "main", "release/v1", "feature/a-b_c.d", "v1.2"])
def test_branch_name_rules_accept_normal_names(tmp_path, name):
    from moshpit.template import check_branch_name
    check_branch_name(_new_repo(tmp_path / "r", "master"), name)
