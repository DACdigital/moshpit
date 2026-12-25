"""A link planted where the spec and roadmap writers write leads nowhere: plan write, hold, reorder and its undo."""

import os
import resource

import pytest

from moshpit.flow import advisor, plan, roadmap_view
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template

PLAN = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add(1, 2) returns 3.", "tasks": [{"title": "Build add", "owns": ["add.py"]}]},
    {"id": "R-2", "title": "Sub", "spec": "1. sub(3, 2) returns 1.", "tasks": [{"title": "Build sub", "owns": ["sub.py"]}]},
]}]}


@pytest.fixture
def project(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")  # a plan is written only in Build
    conn.commit()
    return {"id": "demo", "repo_path": str(repo)}


@pytest.fixture
def outside(tmp_path):
    d = tmp_path / "outside"
    d.mkdir()
    return d


def write(conn, project):
    return plan.write_plan(conn, None, project, PLAN, agent_id=None)


def reorder(conn, project):
    body = roadmap_view.Reorder(kind="item", id="R-2", position=1, reason="first")
    return roadmap_view.reorder(conn, project, body, actor_id="t")


def victim_file(outside):
    victim = outside / "victim"
    victim.write_text("keep")
    return victim


def move_out_and_link(folder, outside):
    target = outside / folder.name
    folder.rename(target)
    folder.symlink_to(target, target_is_directory=True)
    return target


def files(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("rel", [".moshpit/specs/R-1.md", ".moshpit/roadmap.yaml"])
def test_a_plan_write_replaces_a_linked_file_and_does_not_write_through_it(conn, project, repo, outside, rel):
    victim = victim_file(outside)
    link = repo / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(victim)
    write(conn, project)
    assert victim.read_text() == "keep"
    assert not link.is_symlink() and "add" in link.read_text().lower()


def test_a_plan_write_into_a_linked_specs_folder_is_refused_with_no_path(conn, project, repo, outside):
    (repo / ".moshpit" / "specs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(GateError) as e:
        write(conn, project)
    assert (e.value.status, e.value.code) == (409, "PLAN_NOT_SAVED") and str(repo) not in e.value.message
    assert_says_what_to_fix(e.value.message, "specs")
    assert list(outside.iterdir()) == []


def test_a_plan_write_over_a_folder_at_a_spec_name_is_refused_with_no_path(conn, project, repo):
    (repo / ".moshpit" / "specs" / "R-1.md").mkdir(parents=True)
    with pytest.raises(GateError) as e:
        write(conn, project)
    assert (e.value.status, e.value.code) == (500, "PLAN_NOT_SAVED") and str(repo) not in e.value.message


def assert_says_what_to_fix(message, part):
    assert part in message and "not a link" in message and "access" not in message and "try again" in message, message
    assert "ReadError" not in message, message


def hold(conn, project):
    return plan.set_after(conn, project, "item", "R-2", ["R-1"], actor_id="t")


@pytest.mark.parametrize("change", [hold, reorder])
def test_a_roadmap_write_the_disk_refuses_is_a_server_error(conn, project, repo, change):
    write(conn, project)
    path = repo / ".moshpit" / "roadmap.yaml"
    before = path.read_text() + f"note: {'x' * 1_000_000}\n"  # kept by both changes: the new file is over the limit
    path.write_text(before)
    # A file size limit fails the write for root too. Python ignores SIGXFSZ, so the write raises OSError.
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (900_000, limits[1]))
    try:
        with pytest.raises(GateError) as e:
            change(conn, project)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert (e.value.status, e.value.code) == (500, "ROADMAP_WRITE_FAILED") and str(repo) not in e.value.message
    assert path.read_text() == before


def test_a_hold_does_not_write_into_a_hard_linked_roadmap(conn, project, repo, outside):
    write(conn, project)
    path, other = repo / ".moshpit" / "roadmap.yaml", outside / "other.yaml"
    os.link(path, other)
    before = other.read_bytes()
    plan.set_after(conn, project, "item", "R-2", ["R-1"], actor_id="t")
    assert other.read_bytes() == before and "after" in path.read_text()


@pytest.mark.parametrize("change", [hold, reorder])
def test_a_roadmap_behind_a_linked_project_folder_is_not_read(conn, project, repo, outside, change):
    write(conn, project)
    target = move_out_and_link(repo / ".moshpit", outside)
    (target / "roadmap.yaml").write_bytes(b"\xff not utf8")  # reading it would give another answer
    with pytest.raises(GateError) as e:
        change(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_WRITE_FAILED")
    assert_says_what_to_fix(e.value.message, ".moshpit")


def test_the_advisor_does_not_read_a_roadmap_behind_a_linked_project_folder(conn, project, repo, outside):
    write(conn, project)
    project = {**project, "name": "Demo"}
    assert "- M1 Core" in advisor.prompt(conn, project, [])
    move_out_and_link(repo / ".moshpit", outside)
    assert "- M1 Core" not in advisor.prompt(conn, project, [])


@pytest.mark.parametrize("change", [hold, reorder])
@pytest.mark.parametrize("name", ["roadmap.yaml", ".moshpit"])
def test_a_roadmap_with_no_permission_is_answered_with_a_hint_about_access(conn, project, repo, monkeypatch, change, name):
    """The denial is made by the call, so it holds when the tests run as root."""
    write(conn, project)
    real = os.open

    def denied(path, *a, **kw):
        if path == name:
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(GateError) as e:
        change(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_WRITE_FAILED") and str(repo) not in e.value.message
    assert name in e.value.message and "read and write access" in e.value.message
    assert "not a link" not in e.value.message


def link_it(path, outside):
    path.rename(outside / "roadmap.yaml")
    path.symlink_to(outside / "roadmap.yaml")


def make_it_too_large(path, outside):
    with path.open("r+b") as f:
        f.truncate(33 * 1024 * 1024)  # sparse: over the read cap without the disk use


@pytest.mark.parametrize("change", [hold, reorder])
@pytest.mark.parametrize("plant", [link_it, make_it_too_large, lambda path, outside: path.write_bytes(b"\xff")],
                         ids=["link", "too-large", "not-utf8"])
def test_a_roadmap_file_that_cannot_be_read_is_said_to_be_unreadable(conn, project, repo, outside, change, plant):
    write(conn, project)
    plant(repo / ".moshpit" / "roadmap.yaml", outside)
    with pytest.raises(GateError) as e:
        change(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_FILE_UNREADABLE") and str(repo) not in e.value.message


def test_a_reorder_with_no_roadmap_file_is_said_to_be_unreadable(conn, project, repo):
    write(conn, project)
    (repo / ".moshpit" / "roadmap.yaml").unlink()
    with pytest.raises(GateError) as e:
        reorder(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_FILE_UNREADABLE")


@pytest.mark.parametrize("change", [hold, reorder])
def test_a_change_through_a_linked_project_folder_is_refused_and_says_what_to_fix(conn, project, repo, outside, change):
    write(conn, project)
    target = move_out_and_link(repo / ".moshpit", outside)
    before = files(target)
    with pytest.raises(GateError) as e:
        change(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_WRITE_FAILED") and str(repo) not in e.value.message
    assert_says_what_to_fix(e.value.message, ".moshpit")
    assert files(target) == before


def test_a_reorder_does_not_write_through_a_link_at_the_old_temporary_name(conn, project, repo, outside):
    write(conn, project)
    victim = victim_file(outside)
    (repo / ".moshpit" / "roadmap.yaml.tmp").symlink_to(victim)
    reorder(conn, project)
    path = repo / ".moshpit" / "roadmap.yaml"
    assert victim.read_text() == "keep"
    assert not path.is_symlink() and path.read_text().index("R-2") < path.read_text().index("R-1")


def test_a_reorder_refuses_a_linked_decisions_file_and_leaves_it_as_it_is(conn, project, repo, outside):
    write(conn, project)
    victim = victim_file(outside)
    (repo / ".moshpit" / "decisions.md").symlink_to(victim)
    with pytest.raises(GateError) as e:
        reorder(conn, project)
    assert (e.value.status, e.value.code) == (409, "ROADMAP_WRITE_FAILED")
    assert_says_what_to_fix(e.value.message, "decisions.md")
    assert (repo / ".moshpit" / "decisions.md").is_symlink() and victim.read_text() == "keep"


def failing_hook(repo, script):
    """A commit that runs `script` in the checkout and then fails: what an agent could do while moshpit commits."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\n{script}\nexit 1\n")
    hook.chmod(0o755)


@pytest.mark.usefixtures("repo_hooks_run")
def test_the_undo_of_a_reorder_replaces_a_linked_roadmap(conn, project, repo, outside):
    write(conn, project)
    path = repo / ".moshpit" / "roadmap.yaml"
    before, victim = path.read_bytes(), victim_file(outside)
    failing_hook(repo, f"ln -sf '{victim}' .moshpit/roadmap.yaml")
    with pytest.raises(GateError):
        reorder(conn, project)
    assert victim.read_text() == "keep"
    assert not path.is_symlink() and path.read_bytes() == before


@pytest.mark.usefixtures("repo_hooks_run")
def test_the_undo_of_a_reorder_changes_nothing_through_a_linked_project_folder(conn, project, repo, outside):
    write(conn, project)
    moved = outside / "moved"
    failing_hook(repo, f"mv .moshpit '{moved}' && ln -s '{moved}' .moshpit")
    with pytest.raises(GateError) as e:
        reorder(conn, project)
    assert "may need manual repair" in e.value.message
    text = (moved / "roadmap.yaml").read_text()
    assert text.index("R-2") < text.index("R-1")  # the old bytes were not written through the link
    assert (moved / "decisions.md").exists()  # and nothing was removed through it
