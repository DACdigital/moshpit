"""Skip reading: the person's yes writes .moshpit/ and puts the attached project in Build, with no Discovery."""

import threading

import pytest

from moshpit import audit, db, sync, template
from moshpit.attach_routes import Note, save_note
from moshpit.flow import advisor
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError
from tests.conftest import init_repo, run_git
from tests.flow_env import make_api
from tests.test_attach_routes import attach, checksum
from tests.waiting import until


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        yield f


@pytest.fixture
def code(tmp_path):
    """The person's project on `master`, with work that is not committed."""
    code = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    run_git(code, "branch", "-m", "main", "master")
    (code / "app.py").write_text("print('toy')\n")
    run_git(code, "add", "app.py")
    run_git(code, "commit", "-q", "-m", "app")
    (code / "README.md").write_text("changed, not committed\n")
    (code / "notes.txt").write_text("untracked\n")
    return code


def attached(f, code, name="Invoice desk", **more):
    f.ok(attach(f.c, code, name, **more), 201)
    return "invoice-desk"


def skip(f, aid="invoice-desk"):
    return f.c.post(f"/v1/attach/{aid}/skip")


def add(f, folder, name="Invoice desk", **more):
    return f.c.post("/v1/projects", json={"name": name, "repo_path": str(folder), **more})


def refused(r, code, status=409):
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text
    return r.json()["error"]["message"]


def projects(f):
    return [p["id"] for p in f.c.get("/v1/projects").json()["items"]]


def test_skipping_puts_the_project_in_build_with_discovery_and_design_closed(env, code):
    aid = attached(env, code, project_type="small", max_parallel_agents=3, share=25)
    body = env.ok(skip(env), 201)
    assert (body["project_id"], body["state"]) == (aid, "skipped")
    p = env.c.get(f"/v1/projects/{aid}").json()
    assert p["current_phase"] == "build"
    assert {x["id"]: x["status"] for x in p["phases"]} == {"discovery": "done", "design": "done", "build": "active"}
    assert (p["main_branch"], p["max_parallel_agents"], p["share"]) == ("master", 3, 25)
    assert "current_phase: build" in run_git(code, "show", "HEAD:.moshpit/project.yaml")
    assert "type: small" in run_git(code, "show", "HEAD:.moshpit/project.yaml")
    committed = run_git(code, "show", "--name-only", "--format=", "HEAD").split()
    assert all(x.startswith(".moshpit/") or x == ".gitignore" for x in committed)
    # what was not committed stays the person's
    assert run_git(code, "status", "--porcelain").splitlines() == ["M README.md", "?? notes.txt"]
    assert env.c.get(f"/v1/projects/{aid}/discovery").status_code == 200


def test_a_skipped_phase_is_not_told_to_the_advisor_as_signed(env, code):
    aid = attached(env, code)
    env.ok(skip(env), 201)
    with env.c.app.state.flow.conn() as c:
        project = env.c.app.state.flow.project(c, aid)
        assert [t for t in advisor.check(c, project) if t["kind"] == "phase"] == []


def planner_prompt(f, pid, body=None):
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
    f.script.on["planner"] = planner
    f.ok(f.c.post(f"/v1/projects/{pid}/planning/start", json=body), 201)
    return until(lambda: prompts, "the planner has its prompt")[0]


def test_the_planner_is_told_that_there_is_no_brief(env, code):
    aid = attached(env, code)
    env.ok(skip(env), 201)
    text = planner_prompt(env, aid, {"note": "Add a dark mode"})
    assert "This project has no brief" in text and "The approved brief" not in text
    assert "Add a dark mode" in text


@pytest.mark.parametrize("doc, more", [("brief", "\n## Goal\n\nSend invoices from the desk.\n"),
                                       ("architecture", "\n## Current state\n\nSend invoices from the desk.\n")])
def test_a_skipped_project_that_has_a_document_since_gets_it_to_the_planner(env, code, doc, more):
    aid = attached(env, code)
    env.ok(skip(env), 201)
    f = code / ".moshpit" / "discovery" / f"{doc}.md"
    f.write_text((f.read_text() if f.exists() else f"# {doc.capitalize()}\n") + more)
    text = planner_prompt(env, aid)
    assert "Send invoices from the desk." in text and "This project has no brief" not in text


def test_the_planner_of_any_other_project_gets_the_brief(tmp_path, build_api):
    client, f = build_api()
    with client:
        for doc in ("brief", "architecture"):  # also with no document: only a skipped project is told so
            (f.repo / ".moshpit" / "discovery" / f"{doc}.md").unlink(missing_ok=True)
        text = planner_prompt(f, "demo")
    assert "The approved brief and architecture:" in text and "This project has no brief" not in text


@pytest.mark.parametrize("folder, name", [("same", "Invoice desk"), ("same", "Another name"), ("other", "Invoice desk")])
def test_an_attached_folder_or_name_is_not_added_as_a_project(env, code, tmp_path, folder, name):
    attached(env, code)
    target = code if folder == "same" else init_repo(tmp_path.parent / f"{tmp_path.name}-other")
    before = checksum(target)
    refused(add(env, target, name), "PROJECT_ATTACHED")
    assert checksum(target) == before and projects(env) == []


def test_a_skipped_folder_is_a_project_like_any_other(env, code):
    attached(env, code)
    env.ok(skip(env), 201)
    refused(add(env, code), "PROJECT_EXISTS")


def states(f, aid="invoice-desk", pid="invoice-desk"):
    phases = {x["id"]: x["status"] for x in f.c.get(f"/v1/projects/{pid}").json()["phases"]}
    return f.c.get(f"/v1/attach/{aid}").json()["state"], phases


CLOSED = ("skipped", {"discovery": "done", "design": "done", "build": "active"})


def test_an_attached_folder_that_has_moshpit_since_is_added_as_a_project(env, code):
    attached(env, code)
    template.write_template(code, "Invoice desk", main_branch="master")  # as a pull of a colleague's commit would
    refused(skip(env), "ALREADY_HAS_MOSHPIT")
    env.ok(add(env, code), 201)
    # a definition that starts in Discovery stays as it is
    assert states(env) == ("looking", {"discovery": "active", "design": "pending", "build": "pending"})


def test_a_definition_that_starts_in_build_closes_the_attachment_of_its_folder(env, code):
    attached(env, code)
    template.write_template(code, "Another name", main_branch="master", phase="build")
    env.ok(add(env, code, "Another name"), 201)
    assert states(env, pid="another-name") == CLOSED
    assert "This project has no brief" in planner_prompt(env, "another-name")


def test_a_definition_that_starts_in_build_in_a_folder_never_attached_is_added_as_it_is(env, code):
    template.write_template(code, "Invoice desk", main_branch="master", phase="build")
    env.ok(add(env, code), 201)
    p = env.c.get("/v1/projects/invoice-desk").json()
    assert {x["id"]: x["status"] for x in p["phases"]} == {"discovery": "pending", "design": "pending", "build": "active"}


@pytest.mark.parametrize("name", ["yes", "null", "2026", "2026-12-29"], ids=["bool", "null", "number", "date"])
def test_an_id_that_yaml_would_read_as_something_else_stays_the_id(env, code, name):
    env.ok(attach(env.c, code, name), 201)
    assert env.ok(skip(env, name), 201)["project_id"] == name
    assert env.c.get(f"/v1/projects/{name}").json()["name"] == name


def test_a_dead_moshpit_link_is_said_before_the_attachment(env, code):
    attached(env, code)
    (code / ".moshpit").symlink_to(code / "nowhere")
    assert "leads nowhere" in refused(add(env, code), "PROJECT_CONFLICT")


@pytest.mark.parametrize("name", ["Invoice desk \U0001F600", 'Invoice\x7f "desk"\x85 \u2028 ' + "long " * 30])
def test_any_name_is_written_and_read_back(env, code, name):
    env.ok(attach(env.c, code, name), 201)
    aid = template.slugify(name)
    env.ok(skip(env, aid), 201)
    assert env.c.get(f"/v1/projects/{aid}").json()["name"] == name.strip()


def test_a_definition_that_cannot_be_loaded_after_the_commit_is_said_plainly(env, code, monkeypatch):
    attached(env, code)

    def unreadable(*a, **k):
        raise LoadError(["project.yaml: worktree_dir: is a link"])
    monkeypatch.setattr(sync, "load_definition", unreadable)
    message = refused(skip(env), "INVALID_DEFINITION", 422)
    assert "add the folder as a project" in message and str(code) not in message


def _twice(f, code):
    f.ok(skip(f), 201)


def _has_moshpit(f, code):
    (code / ".moshpit").mkdir()


def _dead_link(f, code):
    (code / ".moshpit").symlink_to(code / "nowhere")


def _worktrees_file(f, code):
    (code / ".worktrees").write_text("mine\n")


def _worktrees_link(f, code):
    (code / ".worktrees").symlink_to(code.parent)


def _other_branch(f, code):
    run_git(code, "switch", "-q", "-c", "feature")


def _detached(f, code):
    run_git(code, "switch", "-q", "--detach")


def _removed_moshpit(f, code):
    (code / ".moshpit").mkdir()
    (code / ".moshpit" / "project.yaml").write_text("id: old\n")
    run_git(code, "add", ".moshpit")
    run_git(code, "commit", "-q", "-m", "old")
    (code / ".moshpit" / "project.yaml").unlink()
    (code / ".moshpit").rmdir()


def _name_taken(f, code):
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO project (id, uid, name, repo_path, main_branch, created_at, current_phase)"
                  " VALUES ('invoice-desk','u','x','/nowhere','main','2030-01-01','build')")
        c.commit()


def _folder_taken(f, code):
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO project (id, uid, name, repo_path, main_branch, created_at, current_phase)"
                  " VALUES ('other','u','x',?,'master','2030-01-01','build')", (str(code),))
        c.commit()


def _folder_gone(f, code):
    code.rename(code.with_name(code.name + "-moved"))


def test_a_skipped_folder_whose_moshpit_was_removed_can_be_added_anew(env, code):
    attached(env, code)
    env.ok(skip(env), 201)
    run_git(code, "rm", "-q", "-r", ".moshpit")
    run_git(code, "commit", "-q", "-m", "start over")
    env.ok(add(env, code, "Another name"), 201)


@pytest.mark.parametrize("make, status, error", [
    (_twice, 409, "ATTACH_STATE"),
    (_has_moshpit, 409, "ALREADY_HAS_MOSHPIT"),
    (_dead_link, 409, "ALREADY_HAS_MOSHPIT"),
    (_worktrees_file, 409, "ATTACH_REFUSED"),
    (_worktrees_link, 409, "ATTACH_REFUSED"),
    (_other_branch, 409, "ATTACH_REFUSED"),
    (_detached, 409, "ATTACH_REFUSED"),
    (_removed_moshpit, 409, "ATTACH_REFUSED"),
    (_name_taken, 409, "PROJECT_EXISTS"),
    (_folder_taken, 409, "PROJECT_EXISTS"),
    (_folder_gone, 404, "PATH_NOT_FOUND"),
])
def test_a_skip_that_is_refused_writes_nothing(env, code, make, status, error):
    attached(env, code)
    make(env, code)
    before = checksum(code) if code.exists() else None
    refused(skip(env), error, status)
    assert (checksum(code) if code.exists() else None) == before


def test_skipping_an_unknown_attachment_is_not_found(env):
    refused(skip(env, "nothing"), "ATTACH_NOT_FOUND", 404)


def test_a_commit_that_git_refuses_can_be_tried_again(env, code):
    aid = attached(env, code)
    lock = code / ".git" / "index.lock"
    lock.write_text("")
    message = refused(skip(env), "COMMIT_FAILED")
    assert "remove .moshpit/" in message and str(code) not in message
    assert env.c.get(f"/v1/attach/{aid}").json()["state"] == "looking" and projects(env) == []
    lock.unlink()
    run_git(code, "clean", "-q", "-f", "-d", ".moshpit")
    env.ok(skip(env), 201)


def test_files_that_cannot_be_written_are_said_plainly(env, code, monkeypatch):
    attached(env, code)

    def full(*a, **k):
        raise OSError(28, "No space left on device", str(code))
    monkeypatch.setattr(template, "_copy", full)
    message = refused(skip(env), "WRITE_FAILED")
    assert str(code) not in message


def test_a_save_that_fails_leaves_no_half_project(env, code, monkeypatch):
    aid = attached(env, code)

    record = audit.record

    def broken(conn, project_id, action, *a, **k):
        if action == "skipped reading":
            raise RuntimeError("the disk is full")
        return record(conn, project_id, action, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(audit, "record", broken)
        with pytest.raises(RuntimeError):
            skip(env)
    assert projects(env) == [] and env.c.get(f"/v1/attach/{aid}").json()["state"] == "looking"
    env.ok(add(env, code), 201)  # the files are committed: the folder is added as a project
    assert states(env) == CLOSED
    assert "This project has no brief" in planner_prompt(env, aid)


def test_two_skips_at_once_write_one_project(env, code):
    attached(env, code)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(skip(env).status_code)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(answers) == [201, 409]
    assert run_git(code, "log", "--format=%s").splitlines().count("Add moshpit project definition") == 1


@pytest.mark.parametrize("close_with", ["skip", "wizard"])
def test_the_note_goes_to_the_projects_notes_when_the_folder_starts(env, code, close_with):
    """The page said the note is kept, but nothing showed it and Start dropped an unsaved one. Closing copies the
    saved note to the project's notes, however the folder starts."""
    aid = attached(env, code)
    env.ok(env.c.post(f"/v1/attach/{aid}/note", json={"note": "customers should pay by card"}), 200)
    if close_with == "wizard":
        template.write_template(code, "Another name", main_branch="master", phase="build")
        env.ok(add(env, code, "Another name"), 201)
        pid = "another-name"
    else:
        env.ok(skip(env), 201)
        pid = aid
    rows = env.sql("SELECT text, page FROM feedback_note WHERE project_id = ?", pid)
    assert [(r["text"], r["page"]) for r in rows] == [("customers should pay by card", "/attach")]


def test_a_folder_that_starts_without_a_note_writes_no_note(env, code):
    aid = attached(env, code)
    env.ok(skip(env), 201)
    assert env.sql("SELECT text FROM feedback_note WHERE project_id = ?", aid) == []


def test_a_note_saved_after_the_folder_started_is_refused_and_reaches_no_notes(env, code):
    """A tab left open can save after another tab started the folder, and the note would go nowhere. Start saves the
    note first, so a save that lands after the start is late: refuse it and say where the note already is, in the
    person's own words."""
    aid = attached(env, code)
    env.ok(skip(env), 201)
    message = refused(env.c.post(f"/v1/attach/{aid}/note", json={"note": "a late note"}), "ATTACH_STATE")
    assert "already started" in message and "skipped" not in message, message
    assert env.sql("SELECT text FROM feedback_note WHERE project_id = ?", aid) == []


def test_a_save_racing_the_start_is_refused_not_answered_as_saved(env, code):
    """Start holds the write lock while it changes the state. A save that read the state before the lock and wrote
    after it would answer "Note saved" and miss the project's notes: the row is read again under the lock, so a save
    that arrives while Start holds the lock is refused."""
    aid = attached(env, code)
    db_path = env.c.app.state.db_path
    holder = db.connect(db_path)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("UPDATE attach SET state = 'skipped' WHERE id = ?", (aid,))  # Start's change, under its lock
    at_lock = threading.Event()
    release = threading.Event()

    def trace(statement: str) -> None:  # runs just before each statement on the save's connection
        if statement.startswith("BEGIN IMMEDIATE"):
            at_lock.set()  # the save read the row already; it now waits at the lock
            release.wait(30)  # bounded: the test releases below, or the run fails here

    outcome = []
    conn = db.connect(db_path)
    conn.set_trace_callback(trace)

    def run_save():
        try:
            outcome.append(save_note(aid, Note(note="a late note"), conn))
        except GateError as e:
            outcome.append(e)

    t = threading.Thread(target=run_save)
    t.start()
    try:
        assert at_lock.wait(30), "the save never reached the write lock"
        holder.commit()  # Start's transaction finishes while the save waits at the lock
    finally:
        release.set()
    t.join(30)
    conn.close()
    holder.close()
    assert not t.is_alive()
    assert len(outcome) == 1, outcome
    refusal = outcome[0]
    assert isinstance(refusal, GateError) and (refusal.status, refusal.code) == (409, "ATTACH_STATE"), refusal
    assert "already started" in refusal.message and "skipped" not in refusal.message, refusal.message
    assert env.sql("SELECT note FROM attach WHERE id = ?", aid)[0]["note"] is None
