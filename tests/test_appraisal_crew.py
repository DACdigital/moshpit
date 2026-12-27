"""The writer of reviews joins a project's crew, and keeps the role it was asked for."""

import pytest

from moshpit import appraisal_crew
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError, agent_from_text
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


def live(f, statement):
    with f.c.app.state.flow.conn() as c:
        row = c.execute(statement).fetchone()
    return row[0] if row else None


def commit(f, message="mine"):
    git(f.repo, "add", ".moshpit")
    git(f.repo, "commit", "-qm", message)


def synced(f):
    with f.c.app.state.flow.conn() as c:
        sync_project(c, f.repo)


ADVISOR = "SELECT prompt FROM role WHERE id = 'advisor'"


def ignored_role(f):
    roles = f.repo / ".moshpit" / "roles"
    (roles / "sneaky.md").write_text((roles / "advisor.md").read_text().replace("id: advisor", "id: sneaky", 1))
    (roles / ".gitignore").write_text("sneaky.md\n.gitignore\n")


def hidden_change(f):
    git(f.repo, "update-index", "--skip-worktree", ".moshpit/roles/advisor.md")
    with (f.repo / ".moshpit" / "roles" / "advisor.md").open("a") as out:
        out.write("\nSNEAKY\n")


def open_change(f):
    with (f.repo / ".moshpit" / "roles" / "advisor.md").open("a") as out:
        out.write("\nSNEAKY\n")


def committed_change(f):
    open_change(f)
    commit(f)


@pytest.mark.parametrize("change", [ignored_role, hidden_change, open_change, committed_change])
def test_adding_the_writer_loads_nothing_else(build, change):  # noqa: F811
    f = build
    before = live(f, ADVISOR)
    change(f)
    ensure(f)
    assert live(f, ADVISOR) == before and live(f, "SELECT id FROM role WHERE id = 'sneaky'") is None


@pytest.mark.parametrize("name", ["roles/appraiser.md", "agents/A-30.md"])
def test_a_writer_file_that_is_not_committed_is_not_loaded(build, name):  # noqa: F811
    f = build
    ensure(f)
    path = f.repo / ".moshpit" / name
    if name.startswith("agents"):
        for old in (f.repo / ".moshpit" / "agents").glob("*.md"):
            if "role: appraiser" in old.read_text():
                git(f.repo, "rm", "-q", f".moshpit/agents/{old.name}")
        git(f.repo, "commit", "-qm", "no writer")
        path.write_text("---\nid: A-30\nstage_name: Mine\nrole: appraiser\n---\n")
    else:
        path.write_text(path.read_text() + "\nmine\n")
    sql(f, "DELETE FROM agent WHERE role_id = 'appraiser'")
    sql(f, "DELETE FROM role WHERE id = 'appraiser'")
    at_head = head(f)
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == "DEFINITION_UNCOMMITTED" and head(f) == at_head
    assert live(f, "SELECT id FROM agent WHERE role_id = 'appraiser'") is None


def test_a_role_file_that_is_not_committed_stops_before_an_agent_is_committed(build):  # noqa: F811
    f = build
    (f.repo / ".moshpit" / "roles" / "appraiser.md").write_text("---\nid: appraiser\nname: R\nlabel: R\n"
        "avatar_family: {base: ticket, color: magenta, glyph: pen, prop: notebook}\nmodel: opus\npurpose: p\n---\n")
    at_head = head(f)
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == "DEFINITION_UNCOMMITTED" and head(f) == at_head


@pytest.mark.parametrize("role_row_too", [False, True], ids=["no agent row", "no rows"])
def test_a_writer_that_is_in_the_files_is_loaded_not_added_again(build, role_row_too):  # noqa: F811
    f = build
    aid = ensure(f)
    sql(f, "DELETE FROM agent WHERE role_id = 'appraiser'")
    if role_row_too:
        sql(f, "DELETE FROM role WHERE id = 'appraiser'")
    sql(f, "UPDATE counter SET value = 1 WHERE name = 'agent'")
    at_head = head(f)
    assert ensure(f) == aid and head(f) == at_head
    assert agent(f, aid)["role_id"] == "appraiser" and live(f, "SELECT id FROM role WHERE id = 'appraiser'")
    assert live(f, "SELECT value FROM counter WHERE name = 'agent'") >= int(aid[2:])  # its id is not given out again


def test_a_writer_in_the_files_whose_stage_name_is_taken_asks_for_a_sync(build):  # noqa: F811
    f = build
    ensure(f)
    sql(f, "DELETE FROM agent WHERE role_id = 'appraiser'")
    sql(f, "UPDATE agent SET stage_name = 'Liner Notes' WHERE id = 'A-06'")
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == "DEFINITION_NOT_SYNCED" and "Sync the project" in e.value.message
    assert live(f, "SELECT id FROM agent WHERE role_id = 'appraiser'") is None


def test_files_that_do_not_load_add_no_writer(build):  # noqa: F811
    f = build
    (f.repo / ".moshpit" / "project.yaml").write_text("id: [\n")
    refused(f, "INVALID_DEFINITION")


def test_a_project_that_was_never_synced_to_a_commit_stays_so(build):  # noqa: F811
    f = build
    sql(f, "UPDATE project SET synced_commit = NULL")
    ensure(f)
    assert live(f, "SELECT synced_commit FROM project") is None


@pytest.mark.parametrize("name, text", [("A-30.md", "---\nid: A-30\nrole: appraiser\n---\n"),
                                        ("A-30.md", "---\nid: A-31\nstage_name: S\nrole: appraiser\n---\n")],
                         ids=["a field is missing", "another id than the file name"])
def test_an_agent_text_that_does_not_load_is_refused(name, text):
    with pytest.raises(LoadError):
        agent_from_text(name, text)


def test_a_writer_retired_in_the_files_only_is_not_replaced(build):  # noqa: F811
    f = build
    aid = ensure(f)
    path = f.repo / ".moshpit" / "agents" / f"{aid}.md"
    path.write_text(path.read_text().replace("status: active", "status: retired"))
    commit(f)
    sql(f, "DELETE FROM agent WHERE role_id = 'appraiser'")
    at_head = head(f)
    with pytest.raises(GateError) as e:
        ensure(f)
    assert e.value.code == "REVIEW_WRITER_NOT_ACTIVE" and head(f) == at_head


@pytest.mark.parametrize("waiting", [False, True], ids=["all synced", "a change waits"])
def test_the_synced_commit_moves_only_when_nothing_else_waits(build, waiting):  # noqa: F811
    f = build
    synced(f)
    if waiting:
        committed_change(f)
    before = live(f, "SELECT synced_commit FROM project")
    ensure(f)
    assert live(f, "SELECT synced_commit FROM project") == (before if waiting else head(f))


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
