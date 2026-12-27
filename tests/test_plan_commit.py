"""A plan write and a hold change are one step with their commit (as the scenarios write is): when it fails, the files
and the git index are as before. The commit fails for real: a pre-commit hook that exits 1."""

import copy
import logging

import pytest

from moshpit.flow import gitio, plan
from moshpit.flow.gitio import commit_paths, restoring
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError
from tests.conftest import run_git
from tests.test_safe_spec_writers import PLAN, project  # noqa: F401  (project is a fixture)

ROADMAP = ".moshpit/roadmap.yaml"


def _break_commits(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)


def _write(conn, project, doc=PLAN):
    return plan.write_plan(conn, None, project, doc, agent_id=None)


def _files(repo) -> dict:
    moshpit = repo / ".moshpit"
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in moshpit.rglob("*") if p.is_file()}


def _changed() -> dict:
    doc = copy.deepcopy(PLAN)
    items = doc["milestones"][0]["items"]
    items[0]["spec"] += "\nAnd it says why."
    new = {**copy.deepcopy(items[0]), "id": "R-9", "title": "New"}
    new["tasks"] = [{"title": "A new one", "owns": ["new.py"]}]
    items.append(new)
    return doc


def _clean(repo, before):
    assert _files(repo) == before
    assert run_git(repo, "status", "--porcelain") == ""  # nothing staged either: a new file is gone from the index


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_first_plan_leaves_no_file(repo, conn, project):
    before = _files(repo)
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        _write(conn, project)
    conn.rollback()
    assert e.value.code == "GIT_FAILED"
    _clean(repo, before)


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_replan_puts_the_earlier_files_back(repo, conn, project):
    _write(conn, project)
    before = _files(repo)
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        _write(conn, project, _changed())
    conn.rollback()
    assert e.value.code == "GIT_FAILED"
    _clean(repo, before)
    assert conn.execute("SELECT COUNT(*) FROM roadmap_item WHERE id = 'R-9'").fetchone()[0] == 0


def test_a_spec_that_cannot_be_written_leaves_the_earlier_specs(repo, conn, project, caplog):
    """The second file of the plan is a folder: the first one, already written, comes back."""
    _write(conn, project)
    doc = _changed()
    (repo / ".moshpit" / "specs" / "R-9.md").mkdir()
    before = _files(repo)
    with pytest.raises(GateError) as e:
        _write(conn, project, doc)
    conn.rollback()
    assert e.value.code in ("PLAN_NOT_SAVED", "GIT_FAILED")
    _clean(repo, before)
    assert not [r for r in caplog.records if "could not put" in r.getMessage()]  # unwritten files are not touched


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_link_at_a_spec_name_leaves_none_of_the_plan_behind(repo, conn, project, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("theirs\n")
    spec = repo / ".moshpit" / "specs" / "R-1.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.symlink_to(outside)  # the write replaces the link; after the failure there is nothing to put back
    _break_commits(repo)
    with pytest.raises(GateError):
        _write(conn, project)
    conn.rollback()
    assert not spec.exists() and not spec.is_symlink() and outside.read_text() == "theirs\n"


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_hold_change_puts_the_roadmap_back(repo, conn, project):
    _write(conn, project)
    before = _files(repo)
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        plan.set_after(conn, project, "item", "R-2", ["R-1"], actor_id="t")
    conn.rollback()
    assert e.value.code == "GIT_FAILED"
    _clean(repo, before)


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_restore_that_fails_keeps_the_first_error_and_says_which_file(repo, conn, project, caplog):
    """The hook puts a folder where the roadmap was: it cannot be put back."""
    _write(conn, project)
    _break_commits(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nrm {ROADMAP} && mkdir {ROADMAP}\nexit 1\n")
    with caplog.at_level(logging.ERROR), pytest.raises(GateError) as e:
        plan.set_after(conn, project, "item", "R-2", ["R-1"], actor_id="t")
    conn.rollback()
    assert e.value.code == "GIT_FAILED"
    assert any(ROADMAP in r.getMessage() for r in caplog.records)


R2 = ".moshpit/specs/R-2.md"


@pytest.mark.usefixtures("repo_hooks_run")
def test_an_edit_of_a_spec_survives_a_failed_commit(repo, conn, project):
    _write(conn, project)
    (repo / R2).write_text("a person's edit\n")  # the changed plan leaves this spec as it was
    _break_commits(repo)
    with pytest.raises(GateError):
        _write(conn, project, _changed())
    conn.rollback()
    assert (repo / R2).read_text() == "a person's edit\n"
    assert R2 in run_git(repo, "status", "--porcelain")  # still theirs to commit


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_file_changed_during_the_failed_commit_is_left_and_named(repo, conn, project, caplog):
    _write(conn, project)
    _break_commits(repo)
    (repo / ".git" / "hooks" / "pre-commit").write_text(f"#!/bin/sh\necho theirs > {ROADMAP}\nexit 1\n")
    with caplog.at_level(logging.ERROR), pytest.raises(GateError) as e:
        plan.set_after(conn, project, "item", "R-2", ["R-1"], actor_id="t")
    conn.rollback()
    assert e.value.code == "GIT_FAILED" and (repo / ROADMAP).read_text() == "theirs\n"
    assert any(ROADMAP in r.getMessage() for r in caplog.records)


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_file_that_cannot_be_read_is_named(repo, conn, project, caplog, monkeypatch):
    _write(conn, project)
    real = gitio.snapshot

    def snapshot(where, rel):  # a mode that refuses the read would not stop root
        if rel == ".moshpit/specs/R-1.md":  # the changed plan writes over it
            raise ReadError("R-1.md cannot be read")
        return real(where, rel)

    monkeypatch.setattr(gitio, "snapshot", snapshot)
    _break_commits(repo)
    with caplog.at_level(logging.ERROR), pytest.raises(GateError) as e:
        _write(conn, project, _changed())
    conn.rollback()
    assert e.value.code == "GIT_FAILED"
    assert any(".moshpit/specs/R-1.md" in r.getMessage() for r in caplog.records)


def test_a_failure_after_the_commit_keeps_what_was_committed(repo):
    with pytest.raises(RuntimeError), restoring(repo, ["a.txt"]) as wrote:
        (repo / "a.txt").write_bytes(b"new\n")
        wrote["a.txt"] = b"new\n"
        commit_paths(repo, ["a.txt"], "Add a")
        raise RuntimeError("a later step")
    assert (repo / "a.txt").read_bytes() == b"new\n" and run_git(repo, "status", "--porcelain") == ""
