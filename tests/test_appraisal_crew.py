"""The writer of reviews joins a project's crew, and keeps the role it was asked for."""

import pytest

from moshpit import appraisal_crew
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from moshpit.sync import sync_project
from moshpit.template import git
from tests.test_appraisal_writer import add_writer, build, ended, start_writer  # noqa: F401


def ensure(f):
    with f.c.app.state.flow.conn() as c:
        return appraisal_crew.ensure_writer(c, "demo", "test")


def agent(f, aid):
    with f.c.app.state.flow.conn() as c:
        return dict(c.execute("SELECT * FROM agent WHERE project_id = 'demo' AND id = ?", (aid,)).fetchone())


def sql(f, statement):
    with f.c.app.state.flow.conn() as c:
        c.execute(statement)
        c.commit()


def head(f):
    return git(f.repo, "rev-parse", "HEAD").stdout.strip()


def test_the_writer_is_added_to_the_crew_with_the_leads_model_and_committed(build):  # noqa: F811
    f = build
    aid = ensure(f)
    row = agent(f, aid)
    assert row["role_id"] == "appraiser" and row["def_status"] == "active" and row["stage_name"] == "Liner Notes"
    role = (f.repo / ".moshpit" / "roles" / "appraiser.md").read_text()
    assert '\nmodel: "opus"\n' in role
    assert git(f.repo, "status", "--porcelain", "--", ".moshpit").stdout == ""
    assert set(git(f.repo, "show", "--name-only", "--format=", "HEAD").stdout.split()) == {
        ".moshpit/roles/appraiser.md", f".moshpit/agents/{aid}.md"}


def test_a_writer_that_is_there_is_used_again(build):  # noqa: F811
    f = build
    aid = ensure(f)
    commit = head(f)
    assert ensure(f) == aid and head(f) == commit


def test_a_role_file_that_is_there_is_kept_and_a_taken_stage_name_is_not_taken_again(build):  # noqa: F811
    f = build
    add_writer(f)
    (f.repo / ".moshpit" / "agents" / "A-17.md").write_text(
        "---\nid: A-17\nstage_name: Liner Notes\nrole: advisor\n---\n")
    role = f.repo / ".moshpit" / "roles" / "appraiser.md"
    role.write_text(role.read_text() + "\nA rule of this project.\n")
    git(f.repo, "add", ".moshpit")
    git(f.repo, "commit", "-qm", "mine")
    with f.c.app.state.flow.conn() as c:
        sync_project(c, f.repo)
    aid = ensure(f)
    assert aid != "A-17" and agent(f, aid)["stage_name"] == "Liner Notes 2"
    assert "A rule of this project." in role.read_text()


def refused(f, code):
    commit = head(f)
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == code and head(f) == commit
    assert not (f.repo / ".moshpit" / "roles" / "appraiser.md").exists()


def test_nothing_is_written_off_the_main_branch(build):  # noqa: F811
    f = build
    git(f.repo, "switch", "-qc", "other")
    refused(f, "NOT_ON_MAIN")


def test_nothing_is_written_beside_definition_changes_that_are_not_committed(build):  # noqa: F811
    f = build
    (f.repo / ".moshpit" / "rules" / "mine.md").write_text("new\n")
    refused(f, "DEFINITION_UNCOMMITTED")


def test_a_failed_commit_leaves_no_file_behind(build):  # noqa: F811
    f = build
    lock = f.repo / ".git" / "index.lock"
    lock.write_text("")
    refused(f, "GIT_FAILED")
    lock.unlink()
    assert not list((f.repo / ".moshpit" / "agents").glob("A-17.md"))


def test_a_writer_a_person_retired_is_not_replaced(build):  # noqa: F811
    f = build
    ensure(f)
    sql(f, "UPDATE agent SET def_status = 'retired' WHERE role_id = 'appraiser'")
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == "REVIEW_WRITER_NOT_ACTIVE"


def test_a_queued_writer_whose_role_changed_does_not_start(build):  # noqa: F811
    f = build
    add_writer(f)
    sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")  # every start waits in the queue
    ran = []

    async def writer(client, text, run_tools):
        ran.append(text)

    run_id = start_writer(f, writer)
    mgr = f.c.app.state.flow.get_mgr()
    assert [e.run_id for e in mgr.queue] == [run_id]
    sql(f, "UPDATE agent SET role_id = 'architect' WHERE id = 'A-17'")
    f.script.on["architect"] = writer
    sql(f, "UPDATE project SET max_parallel_agents = 6 WHERE id = 'demo'")
    f.c.portal.call(mgr.wake_queue)
    f.until(lambda: not mgr.queue, "the queued start was taken")
    assert ended(f, run_id) == "failed"
    assert ran == []


def test_the_run_of_a_writer_is_not_resumed(build):  # noqa: F811
    f = build
    add_writer(f)

    async def writer(client, text, run_tools):
        pass

    run_id = start_writer(f, writer)
    ended(f, run_id)
    mgr = f.c.app.state.flow.get_mgr()
    with pytest.raises(RunError) as e:
        f.c.portal.call(mgr.resume_run, "demo", run_id)
    assert e.value.code == "REVIEW_WRITER_RESUME"
