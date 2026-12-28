"""With a lock file on main and no setup command, moshpit suggests one; a person accepts it. A task start whose setup
failed is shown on the task and is not tried again by moshpit itself."""

import os
import shlex

import pytest

from moshpit import commands, sandbox, setup_guard, sync
from tests.command_store import set_command
from tests.conftest import run_git
from tests.flow_env import make_api, make_project


REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
needs_kernel = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))


@pytest.fixture
def project(repo, conn):
    make_project(repo)

    def synced():
        sync.sync_project(conn, repo)
        conn.commit()
        return {p["name"]: p for p in commands.pending(conn, "demo")}
    return repo, conn, synced


@pytest.mark.parametrize("locks, line", [
    (["uv.lock"], "uv sync"),
    (["package-lock.json"], "npm ci"),
    (["uv.lock", "package-lock.json"], "uv sync && npm ci"),
])
def test_a_lock_file_on_main_suggests_the_setup_command_and_blocks_nothing(project, locks, line):
    repo, conn, synced = project
    for name in locks:
        (repo / name).write_text("{}")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a lock file")
    offer = synced()["setup"]
    assert offer["text"] == line and offer["source_file"] == locks[0] and "suggest" in offer["reason"]
    assert commands.runnable(conn, "demo", "setup") is None and commands.waiting(conn, "demo", "setup") is None
    synced()  # the same suggestion stands: not offered anew
    assert len([r for r in conn.execute("SELECT 1 FROM audit_event WHERE action = 'command.proposed'"
                                        " AND object_id = 'setup'")]) == 1


def test_an_accepted_suggestion_runs_and_is_not_shown_as_dropped(project):
    repo, conn, synced = project
    (repo / "uv.lock").write_text("")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a lock file")
    offer = synced()["setup"]
    commands.adopt(conn, "demo", "setup", offer["sha256"], "po")
    conn.commit()
    assert "setup" not in synced()
    assert commands.runnable(conn, "demo", "setup") == ["uv", "sync"]
    assert [c["dropped"] for c in commands.accepted(conn, "demo") if c["name"] == "setup"] == [False]


def test_no_suggestion_beside_a_setup_command_of_the_files_or_of_the_person(project):
    repo, conn, synced = project
    (repo / "uv.lock").write_text("")
    path = repo / ".moshpit" / "project.yaml"
    path.write_text(path.read_text() + "setup_command: make deps\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "both")
    assert synced()["setup"]["text"] == "make deps"
    path.write_text(path.read_text().replace("setup_command: make deps\n", ""))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "without")
    set_command(conn, "setup", "make mine", pid="demo")
    assert "setup" not in synced()


def test_a_lock_file_that_a_merge_brings_is_suggested_and_one_that_leaves_takes_the_suggestion(project):
    repo, conn, synced = project
    assert "setup" not in synced()
    project_row = {"id": "demo", "repo_path": str(repo), "main_branch": "main"}

    def merged(change):
        before = run_git(repo, "rev-parse", "HEAD")
        change()
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-q", "-m", "a merge")
        conn.commit()
        sync.reread_commands(conn, project_row, before, run_git(repo, "rev-parse", "HEAD"))
        return {p["name"]: p["text"] for p in commands.pending(conn, "demo")}
    assert merged(lambda: (repo / "package-lock.json").write_text("{}"))["setup"] == "npm ci"
    assert "setup" not in merged(lambda: (repo / "package-lock.json").unlink())


def test_a_file_name_that_is_not_utf8_does_not_stop_the_sync_or_the_read_after_a_merge(project):
    repo, conn, synced = project
    with open(os.path.join(os.fsencode(repo), b"caf\xe9"), "wb"):
        pass
    (repo / "uv.lock").write_text("")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a Latin-1 name")
    assert synced()["setup"]["text"] == "uv sync"
    before = run_git(repo, "rev-parse", "HEAD")
    (repo / "package-lock.json").write_text("{}")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a merge")
    conn.commit()
    project_row = {"id": "demo", "repo_path": str(repo), "main_branch": "main"}
    sync.reread_commands(conn, project_row, before, run_git(repo, "rev-parse", "HEAD"))
    assert {p["name"]: p["text"] for p in commands.pending(conn, "demo")}["setup"] == "uv sync && npm ci"


def test_a_removed_suggestion_is_offered_again_as_a_suggestion_and_a_new_lock_file_is_not_called_dropped(project):
    repo, conn, synced = project
    (repo / "uv.lock").write_text("")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a lock file")

    def adopt():
        commands.adopt(conn, "demo", "setup", synced()["setup"]["sha256"], "po")
        conn.commit()
    adopt()
    commands.remove(conn, "demo", "setup", "po")
    conn.commit()
    [offer] = [p for p in commands.pending(conn, "demo") if p["name"] == "setup"]
    assert offer["reason"] == commands.SUGGESTED
    adopt()
    (repo / "package-lock.json").write_text("{}")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "a second lock file")
    assert synced()["setup"]["text"] == "uv sync && npm ci"
    assert [c["dropped"] for c in commands.accepted(conn, "demo") if c["name"] == "setup"] == [False]
    assert commands.runnable(conn, "demo", "setup") == ["uv", "sync"]  # in force until the person decides


FAILS = shlex.join(["python3", "-c", "print('no', 'luck'); raise SystemExit(3)"])


@needs_kernel
@pytest.mark.parametrize("person", ["accepts another", "removes it"])
def test_a_start_whose_setup_failed_is_shown_on_the_task_and_not_tried_again_by_itself(tmp_path, repo, monkeypatch,
                                                                                       person):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        tid = f.plan_and_approve_specs()[0]
        pid = f.sql("SELECT id FROM project")[0]["id"]

        def accept(line):
            with f.c.app.state.flow.conn() as c:
                set_command(c, "setup", line, pid=pid)

        def refusals():
            return [r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action ="
                                               " 'task start refused'", tid)]

        def waits():
            return {w["task_id"]: w["reason"] for w in f.ok(f.post("/build/dispatcher/pass"))["waiting"]}

        accept(FAILS)
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        sent = f.ok(f.post("/build/dispatch"))  # the person sends it
        assert sent["started"] == [] and "no luck" in sent["waiting"][0]["reason"]  # they see the output
        assert len(refusals()) == 1 and "setup command failed (3" in refusals()[0] and "no luck" not in refusals()[0]
        assert "setup command failed (3" in waits()[tid] and len(refusals()) == 1  # not run again by moshpit
        assert f.task(tid)["status"] == "ready"
        if person == "accepts another":  # moshpit tries again
            accept("true")
        else:  # no setup would run
            with f.c.app.state.flow.conn() as c:
                commands.remove(c, pid, "setup", "po")
                c.commit()
        assert f.ok(f.post("/build/dispatcher/pass"))["started"][0]["task_id"] == tid
