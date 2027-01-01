"""Who calls the push of a task branch: the end of a run of the task, the start of the lead after Kill the amps, and the
start of the server after a push it ended. The app, the sandboxed import, the mirror and the server repo are real; the
agents and the ssh in front of the server are fake. Keys are FAKE."""

import asyncio
import fcntl
import json
import shutil
import threading
from types import SimpleNamespace

import pytest
import yaml

from moshpit import audit, cli, db, gitsafe, mirror, mirror_import, mirror_remote, sandbox, stops
from moshpit.flow.gitio import REPO_LOCK
from moshpit.workers.claude import ClaudeAdapter
from moshpit.integrations import push, task_push
from tests.test_browser_runs import unended
from tests.conftest import fake_push_files, run_git
from tests.flow_env import builder, commit_in
from tests.test_flow import GOOD_ADD, build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_mirror_trust_host import BLOB
from tests.test_push import env  # noqa: F401  (fixture)
from tests.test_push_task import BRANCH, FAKE_SSH, KEY, LS_REMOTE, PUSH, SERVER_MAIN, URL, w  # noqa: F401  (w is a fixture)
from tests.waiting import until

needs_sandbox = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
KILLED = "Not pushed: the project is stopped. Start the lead to push again."


def held(conn) -> list:
    return [json.loads(r["args"]) for r in conn.execute("SELECT args FROM held_step WHERE step = 'push_held'")]


def noted(w):  # noqa: F811
    return task_push.run_commit(w.conn, w.project, "T-1", run_id="R-1", is_last=lambda: True)


def kill(w):  # noqa: F811
    stops.stop(w.conn, "p", stops.PROJECT)
    w.conn.commit()


# ---------------------------------------------------------------- the import before the push


@needs_sandbox
def test_the_head_of_the_task_branch_is_noted_then_imported_and_pushed(w):  # noqa: F811
    w.project["repo_path"] = str(w.work)
    w.start()
    sha = w.commit({"t.txt": "task\n"})
    assert noted(w) == sha
    out = w.push(sha)
    assert out["outcome"] == "ok" and w.refs()[BRANCH] == sha and w.rows()[0]["commit"] == sha


@pytest.mark.parametrize("step", ["the branch is read", "the commit is imported"])
def test_a_repo_that_cannot_be_read_is_shown_as_not_pushed(w, step):  # noqa: F811
    if step == "the branch is read":  # the project's repo does not exist
        assert noted(w) is None
    else:
        assert w.push("1" * 40)["outcome"] == "refused"
    [row] = w.rows()
    assert row["outcome"] == "refused" and w.calls() == [] and held(w.conn) == []
    assert task_push.not_pushed(w.conn, "p") == [{"id": "T-1", "title": "t", "text": row["text"]}]
    assert w.project["repo_path"] not in json.dumps(w.rows())


@pytest.mark.parametrize("flag", [None, False])
def test_with_the_flag_off_nothing_changes_at_all(w, monkeypatch, flag):  # noqa: F811
    w.task()
    kill(w)
    w.push()  # held while it was on: a reason is stored
    assert task_push.not_pushed(w.conn, "p")
    w.configure(task_branches=flag)
    monkeypatch.setattr(mirror_import, "import_task", lambda *a, **k: pytest.fail("imported"))
    monkeypatch.setattr(mirror_import, "task_head", lambda *a, **k: pytest.fail("the repo was read"))
    before = list(w.conn.iterdump()), run_git(w.mirror, "for-each-ref")
    assert noted(w) is None and w.push()["outcome"] == "off" and task_push.not_pushed(w.conn, "p") == [] and w.calls() == []
    assert (list(w.conn.iterdump()), run_git(w.mirror, "for-each-ref")) == before


# ---------------------------------------------------------------- the default of the autonomous mode


def autonomous(w, **push):
    w.sql("UPDATE project SET autonomy = 'autonomous'")
    (w.data / "known_hosts" / "p").write_text(f"forge.invalid ssh-ed25519 {BLOB}\n")
    w.configure(**{"task_branches": None, "branches": None, **push})


def test_in_autonomous_mode_a_task_branch_is_pushed_without_a_switch(w):  # noqa: F811
    sha = w.task()
    autonomous(w)
    assert w.push()["outcome"] == "ok" and w.refs() == {"refs/heads/main": w.first, BRANCH: sha}
    assert task_push.not_pushed(w.conn, "p") == []


@pytest.mark.parametrize(("push", "outcome"), [
    ({"task_branches": False}, "off"), ({"branches": []}, "skipped"), ({"branches": ["main"]}, "skipped"),
    *(({key: False}, "failed") for key in ("task_branch", "task-branches", "taskBranches", "Task_branches")),
    ({"branch": ["main"]}, "failed"), ({"task_branch": False, "task_branches": True}, "failed"),
    ({"task_branch": True, "task_branches": False}, "off")], ids=str)
def test_what_the_person_wrote_wins_over_the_default(w, push, outcome):  # noqa: F811
    w.task()
    autonomous(w, **push)
    assert w.push()["outcome"] == outcome and w.calls() == []


def test_a_switch_to_supervised_while_the_push_asks_the_server_lets_nothing_leave(w):  # noqa: F811
    w.task()
    autonomous(w)
    t, out = w.push_in_a_thread(hold=LS_REMOTE)
    w.sql("UPDATE project SET autonomy = 'supervised'")
    w.release(t)
    assert out["code"] == "SETTINGS_CHANGED" and BRANCH not in w.refs()


def no_host_key(w):
    (w.data / "known_hosts" / "p").unlink()


def no_mirror(w):
    shutil.rmtree(w.mirror)


def no_main(w):
    run_git(w.mirror, "update-ref", "-d", "refs/heads/main")


def altered_mirror(w):
    (w.mirror / "config").write_text("")


MISSING = {
    "no push section": (lambda w: (w.data / "integrations.yaml").unlink(), ("push.remote", "push.key")),
    "no remote": (lambda w: autonomous(w, remote=None), ("push.remote",)),
    "a remote that is no ssh address": (lambda w: autonomous(w, remote="https://x@forge.invalid/r.git"), ("push.remote",)),
    "no key": (lambda w: autonomous(w, key=None), ("push.key",)),
    "no key file": (lambda w: autonomous(w, key="/no/such/key"), ("push.key",)),
    "a key of an unknown user": (lambda w: autonomous(w, key="~no-such-user-fake/k"), ("push.key",)),
    "no confirmed host key": (no_host_key, ("mirror trust-host p",)),
    "a host key of another host": (lambda w: autonomous(w, remote="git@other.invalid:o/r.git"), ("mirror trust-host p",)),
    "a host key of another port": (lambda w: autonomous(w, remote="ssh://git@forge.invalid:2222/o/r.git"),
                                   ("mirror trust-host p",)),
    "a key nobody knows": (lambda w: autonomous(w, task_branch=False), ("p.push has unknown keys: task_branch (",)),
    "no mirror": (no_mirror, ("mirror setup p",)),
    "no main in the mirror": (no_main, ("a main branch in the push mirror, confirmed by you: run `moshpit mirror setup p`",)),
    "a mirror that cannot be used": (altered_mirror, ("the mirror config or its check file does not match",)),
    "a file that cannot be read": (lambda w: (w.data / "integrations.yaml").write_text("a: ["), ("integrations.yaml",)),
}


@pytest.mark.parametrize(("change", "says"), MISSING.values(), ids=MISSING)
def test_in_autonomous_mode_the_page_names_what_the_push_still_needs(w, change, says):  # noqa: F811
    autonomous(w)
    change(w)
    [note] = task_push.not_pushed(w.conn, "p")
    assert note["title"] == "Task branches are not pushed yet" and all(s in note["text"] for s in says)
    wrong = says[0].startswith(("p.push has", "integrations.yaml"))  # the file is wrong: nothing is missing
    assert note["text"].startswith("integrations.yaml" if wrong else "Missing: ")
    hints = ("push.remote", "push.key", "trust-host", "mirror setup", "confirm-main")
    if len(says) == 1:  # only what is missing
        assert [h for h in hints if h in note["text"]] == [h for h in hints if h in says[0]]
    assert "no/such" not in note["text"] and "x@" not in note["text"]
    w.sql("UPDATE project SET autonomy = 'supervised'")
    assert task_push.not_pushed(w.conn, "p") == []


def test_the_page_says_nothing_when_the_push_is_switched_off(w):  # noqa: F811
    autonomous(w, task_branches=False, remote=None)
    assert task_push.not_pushed(w.conn, "p") == []


@pytest.mark.parametrize("unset", ["remote", "key"])
def test_a_run_of_an_autonomous_project_without_a_server_leaves_no_audit_row(w, unset):  # noqa: F811
    w.task()
    autonomous(w, **{unset: None})
    assert noted(w) is None and w.push()["outcome"] == "off" and w.rows() == []


def test_a_run_whose_end_is_not_recorded_is_not_pushed(w):  # noqa: F811
    w.task()
    w.sql("UPDATE run SET status = 'running'")
    assert w.push()["code"] == "RUN_NOT_ENDED" and w.calls() == []


# ---------------------------------------------------------------- a push whose answer was lost, and the delete


def test_a_failed_push_whose_commit_is_on_the_server_counts_as_done(w):  # noqa: F811
    sha = w.task()
    ssh = w.dir / "ssh"
    ssh.write_text(ssh.read_text().replace("exec git receive-pack", "git receive-pack") + "\nexit 1\n")
    out = w.push()
    assert out["outcome"] == "ok" and w.refs()[BRANCH] == sha
    assert mirror_remote.pushed_sha(w.data, "p", "main", remote=URL, ref=BRANCH) == sha


def test_the_remote_branch_delete_waits_for_a_push_under_way(env):  # noqa: F811
    env.configure()
    run_git(env.repo, "branch", "task/T-1")
    run_git(env.repo, "push", "-q", "origin", "task/T-1")
    path, out = env.conn.execute("PRAGMA database_list").fetchone()[2], []

    def delete():
        c = db.connect(path)
        out.append(push.delete_remote_branch(c, env.project, "task/T-1", actor_type="human", actor_id="m"))
        c.close()
    t = threading.Thread(target=delete, daemon=True)
    with mirror.push_lock(env.dir, "p"):
        t.start()
        t.join(0.7)
        assert t.is_alive() and run_git(env.bare, "branch", "--list", "task/T-1")
    t.join(60)
    assert out[0]["outcome"] == "deleted"


# ---------------------------------------------------------------- what waits


def test_the_newest_commit_a_kill_holds_is_kept_and_each_task_has_one(w):  # noqa: F811
    w.task()
    kill(w)
    w.push()
    sha = w.imported(w.commit({"t.txt": "more\n"}))
    w.push()
    stops.keep(w.conn, "p", "push_held", ["p", "T-2", "R-2", "x"])
    w.push()
    assert sorted(held(w.conn)) == [["p", "T-1", "R-1", sha], ["p", "T-2", "R-2", "x"]]


@pytest.mark.parametrize("change,code,shown", [
    (None, "OK", False),
    ("UPDATE run SET exit_reason = 'stopped'", "STOPPED", True),
    ("UPDATE task SET status = 'done'", "TASK_STATUS", False),
], ids=["pushed", "the run was stopped", "the task is done"])
def test_what_the_person_sees_after_the_kill_is_lifted(w, change, code, shown):  # noqa: F811
    w.task()
    kill(w)
    w.push()
    assert [x["text"] for x in task_push.not_pushed(w.conn, "p")] == [KILLED]
    stops.lift(w.conn, "p")
    w.conn.commit()
    if change:
        w.sql(change)
    assert w.push()["code"] == code
    texts = [x["text"] for x in task_push.not_pushed(w.conn, "p")]
    assert texts == (["Not pushed: the last run was stopped. The commits go with the next push of this task."] if shown else [])


def test_a_held_commit_that_the_task_left_behind_is_not_pushed_over_the_newer_one(w):  # noqa: F811
    old = w.task()
    kill(w)
    w.push()
    stops.lift(w.conn, "p")
    w.conn.commit()
    new = w.imported(w.commit({"t.txt": "more\n"}))
    assert w.push(old)["code"] == "MOVED" and BRANCH not in w.refs()
    assert w.push(new)["outcome"] == "ok" and w.refs()[BRANCH] == new
    assert w.push(old)["code"] == "MOVED" and task_push.not_pushed(w.conn, "p") == []


def test_a_commit_the_server_already_has_is_not_shown_as_waiting(w):  # noqa: F811
    w.task()
    w.push()
    kill(w)
    w.push()
    stops.lift(w.conn, "p")
    w.conn.commit()
    assert w.push()["code"] == "NO_NEW_COMMITS" and task_push.not_pushed(w.conn, "p") == []


def test_a_held_push_and_its_reason_are_stored_together_or_not_at_all(w, monkeypatch):  # noqa: F811
    w.task()
    kill(w)

    def boom(*a, **k):
        raise RuntimeError
    with monkeypatch.context() as m:
        m.setattr(audit, "record", boom)
        w.push()
    assert held(w.conn) == [] and not w.conn.in_transaction
    w.push()
    assert len(held(w.conn)) == 1 and task_push.not_pushed(w.conn, "p")


def test_the_list_of_what_waits_takes_the_same_number_of_queries_for_one_task_and_for_many(w):  # noqa: F811
    def queries() -> int:
        seen = []
        w.conn.set_trace_callback(seen.append)
        task_push.not_pushed(w.conn, "p")
        w.conn.set_trace_callback(None)
        return len(seen)
    w.task()
    one = queries()
    for n in range(2, 9):
        w.sql("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
              f" VALUES ('p','T-{n}','u{n}','P-1','t','building','task/T-{n}','po','t')")
    assert queries() == one


# ---------------------------------------------------------------- the server stops


def test_a_command_is_killed_when_its_stop_is_set(tmp_path):
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    with sandbox.stoppable(stop):
        r = sandbox.run_host_group(["sleep", "60"], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, timeout=50, max_output=10)
    assert r.limit == "stopped" and r.returncode is None
    assert sandbox.run_host_group(["true"], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, timeout=50, max_output=10).ok


@pytest.mark.parametrize("call", [SERVER_MAIN, LS_REMOTE, PUSH], ids=["server-main", "ls-remote", "push"])
def test_a_push_the_server_stop_ends_is_kept_for_the_next_start(w, call):  # noqa: F811
    sha, stopping, out = w.task(), threading.Event(), {}
    (w.dir / f"hold{call}").touch()

    def work():
        c = db.connect(w.conn.execute("PRAGMA database_list").fetchone()[2])
        out.update(task_push.push_task_branch(c, w.project, "T-1", run_id="R-1", sha=sha, stopping=stopping))
        c.close()
    t = threading.Thread(target=work, daemon=True)
    t.start()
    until((w.dir / "held").exists, "the push reached the network")
    stopping.set()
    t.join(30)
    assert out["code"] == "SERVER_STOPPED" and held(w.conn) == [["p", "T-1", "R-1", sha]] and BRANCH not in w.refs()
    assert [x["text"] for x in task_push.not_pushed(w.conn, "p")] == [task_push.SERVER_STOPPED]
    w.release()
    assert w.push()["outcome"] == "ok" and task_push.not_pushed(w.conn, "p") == []


@pytest.mark.parametrize("why", ["the server stops", "a person stopped the run"])
def test_a_push_that_must_not_go_does_not_even_import_the_commit(w, monkeypatch, why):  # noqa: F811
    sha, stopping = w.task(), threading.Event()
    monkeypatch.setattr(mirror_import, "import_task", lambda *a, **k: pytest.fail("imported"))
    if why == "the server stops":
        stopping.set()
    else:
        w.sql("UPDATE run SET exit_reason = 'stopped'")
    out = task_push.push_task_branch(w.conn, w.project, "T-1", run_id="R-1", sha=sha, stopping=stopping)
    assert out["code"] == ("SERVER_STOPPED" if why == "the server stops" else "STOPPED") and w.calls() == []


def test_a_stop_just_before_the_push_sends_nothing(w, monkeypatch):  # noqa: F811
    sha, stopping, real = w.task(), threading.Event(), mirror_remote.push_ref

    def push_ref(*a, last_check, **k):
        def check():
            stopping.set()
            last_check()
        return real(*a, last_check=check, **k)
    monkeypatch.setattr(mirror_remote, "push_ref", push_ref)
    out = task_push.push_task_branch(w.conn, w.project, "T-1", run_id="R-1", sha=sha, stopping=stopping)
    assert out["code"] == "SERVER_STOPPED" and len(w.calls()) == 2 and held(w.conn)


# ---------------------------------------------------------------- in the app


class Forge:
    def __init__(self, f, data, folder, monkeypatch):
        self.f, self.data, self.dir = f, data, folder
        folder.mkdir()
        self.server = folder / "server.git"
        run_git(folder, "init", "-q", "--bare", "-b", "main", str(self.server))
        run_git(f.repo, "push", "-q", str(self.server), "main")
        ssh = folder / "ssh"
        ssh.write_text(FAKE_SSH.replace("@DIR@", str(folder)).replace("@BARE@", str(self.server)))
        ssh.chmod(0o755)
        monkeypatch.setattr(gitsafe, "SSH", str(ssh))
        self.key = fake_push_files(folder, data, "demo")
        self.turn(False)
        assert cli.main(["mirror", "setup", "demo", "--db", str(f.c.app.state.db_path)]) == 0
        assert run_git(mirror.mirror_path(data, "demo"), "rev-parse", "main") == run_git(f.repo, "rev-parse", "main")
        (folder / "calls").unlink()  # the calls of a push are counted from 1
        self.turn(True)

    def turn(self, on: bool):
        (self.data / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"push": {
            "remote": URL, "key": self.key, "branches": ["task/*"], "task_branches": on}}}))

    def branch(self, tid):
        return run_git(self.server, "for-each-ref", "--format=%(objectname)", f"refs/heads/task/{tid}")

    def head(self, tid):
        return run_git(self.f.repo, "rev-parse", f"refs/heads/task/{tid}")

    def rows(self):
        return [json.loads(r["detail"]) for r in self.f.sql("SELECT detail FROM audit_event WHERE action = 'forge push' ORDER BY id")]

    def held(self):
        return self.f.sql("SELECT args FROM held_step WHERE step = 'push_held'")

    def run_of(self, tid):
        return self.f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                          " WHERE a.role_id = 'backend-dev' ORDER BY r.rowid DESC LIMIT 1")[0]["id"]

    def runs_ended(self):
        """The builder's run and the reviewer's."""
        self.f.until(lambda: len(self.f.sql(
            "SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
            " WHERE a.role_id IN ('backend-dev', 'reviewer') AND r.status != 'running'")) >= 2, "both runs ended")

    def ended_again(self, tid):
        """The run manager's call at the end of a run."""
        flow = self.f.c.app.state.flow
        self.f.c.portal.call(flow.on_task_run_ended, "demo", tid, self.run_of(tid))


@pytest.fixture
def forge(build_flow, data_dir, tmp_path, monkeypatch):  # noqa: F811
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])
    build_flow.script.on["reviewer"] = reviewer
    return Forge(build_flow, data_dir, tmp_path / "forge", monkeypatch)


@needs_sandbox
def test_a_run_that_ends_pushes_its_task_branch(forge):
    f = forge.f
    tid = build_one(f)[0]
    f.until(lambda: forge.branch(tid), "the branch is on the server")
    assert forge.branch(tid) == forge.head(tid)
    f.until(lambda: forge.rows(), "the audit row")
    forge.runs_ended()
    assert [r["run"] for r in forge.rows()] == [forge.run_of(tid)]
    assert f.get("/next").json()["not_pushed"] == []


@needs_sandbox
def test_only_the_run_that_works_on_the_branch_asks_for_a_push(forge, monkeypatch):
    f, asked, ended = forge.f, [], []
    flow = f.c.app.state.flow
    real = flow.on_run_end
    monkeypatch.setattr(flow, "on_task_run_ended", lambda pid, tid, run: asked.append((tid, run)))
    monkeypatch.setattr(flow, "on_run_end", lambda: (ended.append(1), real()))  # called last at the end of each run
    tid = build_one(f)[0]
    f.until(lambda: len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 1, "the review")
    forge.runs_ended()
    f.until(lambda: len(ended) >= 2, "both runs told the flow")
    assert asked == [(tid, forge.run_of(tid))]


@needs_sandbox
def test_a_push_that_waits_for_a_busy_mirror_stops_nothing_else(forge, monkeypatch):
    """A setup in another process can hold the mirror for minutes. The server answers, the database takes a write and the
    repo lock is free all that time."""
    f, go, waits, real = forge.f, threading.Event(), threading.Event(), mirror_import.import_task
    free: dict = {}

    def import_task(*a, **k):
        waits.set()
        return real(*a, **k)
    monkeypatch.setattr(mirror_import, "import_task", import_task)

    def others():
        free["answers"] = f.get("/next").status_code == 200
        with f.c.app.state.flow.conn() as c:
            db.begin_write(c)
            c.rollback()
        free["database"] = True
        with REPO_LOCK:
            free["repo lock"] = True
    build = builder({"add.py": GOOD_ADD})

    async def dev(*a):
        while not go.is_set():
            await asyncio.sleep(0.02)
        await build(*a)
    f.script.on["backend-dev"] = dev
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    with open(mirror.lock_path(forge.data, "demo"), "rb+") as held_outside:
        fcntl.flock(held_outside, fcntl.LOCK_EX)
        go.set()
        assert waits.wait(30)
        t = threading.Thread(target=others, daemon=True)
        t.start()
        t.join(20)
        assert free == {"answers": True, "database": True, "repo lock": True} and not forge.rows()
    f.until(lambda: forge.branch(tid) == forge.head(tid), "pushed when the mirror was free")


@needs_sandbox
def test_an_error_around_the_push_is_logged_by_its_type_and_the_next_push_works(forge, monkeypatch, caplog):
    f, flow = forge.f, forge.f.c.app.state.flow
    forge.turn(False)
    tid = build_one(f)[0]
    forge.runs_ended()
    forge.turn(True)
    with monkeypatch.context() as m:
        m.setattr(task_push, "push_task_branch", lambda *a, **k: (_ for _ in ()).throw(PermissionError("/a/path")))
        f.c.portal.call(flow._push_task, "demo", tid, forge.run_of(tid))
    lines = [r.getMessage() for r in caplog.records if "push of a task branch" in r.getMessage()]
    assert lines == ["the push of a task branch did not run: PermissionError"]
    f.c.portal.call(flow._push_task, "demo", tid, forge.run_of(tid))
    assert forge.branch(tid) == forge.head(tid)


@needs_sandbox
def test_a_push_that_a_live_process_holds_back_is_shown_as_not_pushed(forge, monkeypatch):
    f, flow = forge.f, forge.f.c.app.state.flow
    forge.turn(False)
    tid = build_one(f)[0]
    forge.runs_ended()
    forge.turn(True)

    async def held(self, *folders):
        return True

    monkeypatch.setattr(ClaudeAdapter, "held", held)
    f.c.portal.call(flow._push_task, "demo", tid, forge.run_of(tid))
    with flow.conn() as c:
        [shown] = task_push.not_pushed(c, "demo")
    assert "could not be ended" in shown["text"] and not forge.branch(tid)


@needs_sandbox
def test_a_push_waits_for_a_browser_session_that_did_not_end(forge, tmp_path):
    f, flow = forge.f, forge.f.c.app.state.flow
    forge.turn(False)
    tid = build_one(f)[0]
    forge.runs_ended()
    forge.turn(True)
    folder = f.sql("SELECT worktree_path FROM task WHERE id = ?", tid)[0]["worktree_path"]
    flow.get_mgr().browsers = unended(tmp_path, folder).pool
    f.c.portal.call(flow._push_task, "demo", tid, forge.run_of(tid))
    with flow.conn() as c:
        [shown] = task_push.not_pushed(c, "demo")
    assert "could not be ended" in shown["text"] and not forge.branch(tid)


@needs_sandbox
def test_a_push_held_by_kill_goes_out_when_the_lead_starts_and_does_not_hold_up_the_start(forge):
    f = forge.f
    forge.turn(False)
    tid = build_one(f)[0]
    forge.runs_ended()
    assert forge.rows() == [] and not forge.branch(tid)
    forge.turn(True)
    assert f.c.post("/v1/stop-all").status_code == 200
    forge.ended_again(tid)
    f.until(lambda: forge.held(), "the push is kept")
    assert [x["text"] for x in f.get("/next").json()["not_pushed"]] == [KILLED]
    stops.keep(c := db.connect(f.c.app.state.db_path), "demo", "dispatch_resumed", [])  # a later step of the same replay
    c.commit()
    c.close()

    (forge.dir / "hold1").touch()  # the push hangs on the network
    assert f.post("/lead").status_code in (200, 201)
    f.until((forge.dir / "held").exists, "the push goes out")
    f.until(lambda: not f.sql("SELECT 1 FROM held_step"), "the other held steps did not wait for it")
    assert not forge.branch(tid) and f.sql("SELECT 1 FROM run WHERE status = 'running' AND agent_id = 'A-01'")
    (forge.dir / "release").touch()
    f.until(lambda: forge.branch(tid) == forge.head(tid), "the held commit is on the server")
    f.until(lambda: [r["code"] for r in forge.rows()] == ["STOPPED", "OK"], "both rows")
    f.until(lambda: f.get("/next").json()["not_pushed"] == [], "nothing is shown any more")


@pytest.fixture
def built(forge):
    """A finished build that was not pushed: (task id, the commit of its run)."""
    forge.turn(False)
    tid = build_one(forge.f)[0]
    forge.runs_ended()
    forge.turn(True)
    return tid, forge.head(tid)


def later_run_commits(forge, tid):
    path = forge.f.sql("SELECT worktree_path FROM task WHERE id = ?", tid)[0]["worktree_path"]
    commit_in(path, {"later.py": "x = 1\n"})
    return forge.head(tid)


@pytest.fixture
def busy_mirror(forge):
    """Another process holds the project's mirror until the test calls the value."""
    with open(mirror.lock_path(forge.data, "demo"), "rb+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield lambda: fcntl.flock(f, fcntl.LOCK_UN)


@needs_sandbox
def test_a_push_that_waits_for_the_mirror_never_takes_the_commits_of_a_later_run(forge, built, busy_mirror, monkeypatch):
    (tid, own), waits, real = built, threading.Event(), mirror_import.import_task

    def import_task(*a, **k):
        waits.set()
        return real(*a, **k)
    monkeypatch.setattr(mirror_import, "import_task", import_task)
    forge.ended_again(tid)
    assert waits.wait(30)
    newer = later_run_commits(forge, tid)
    busy_mirror()
    forge.f.until(forge.rows, "the push ended")
    assert newer != own and forge.branch(tid) == own


@needs_sandbox
def test_a_push_queued_behind_another_one_never_takes_the_commits_of_a_later_run(forge, built, monkeypatch):
    f, (tid, own), read, real = forge.f, built, threading.Event(), gitsafe.run_agent
    lock = f.c.app.state.flow._push_locks["demo"]

    def run_agent(*a, **k):
        out = real(*a, **k)
        if k.get("operation") == "read_head":
            read.set()
        return out
    monkeypatch.setattr(gitsafe, "run_agent", run_agent)
    f.c.portal.call(lock.acquire)  # the push of another task hangs
    forge.ended_again(tid)
    assert read.wait(30), "the branch is read before the push waits"
    later_run_commits(forge, tid)
    f.c.portal.call(lock.release)
    f.until(forge.rows, "the push ended")
    assert forge.branch(tid) == own


@needs_sandbox
def test_a_run_that_ends_after_the_next_one_started_leaves_the_push_to_that_one(forge, built, monkeypatch):
    f, (tid, _own) = forge.f, built
    monkeypatch.setitem(f.c.app.state.runs.task_run, ("demo", tid), "A-05.99")
    f.c.portal.call(f.c.app.state.flow._push_task, "demo", tid, forge.run_of(tid))
    assert forge.rows() == [] and not forge.branch(tid)


def test_the_last_run_of_a_task_is_known_before_its_worker_can_commit_and_is_never_a_reviewer(build_flow):  # noqa: F811
    f, runs, seen, build = build_flow, build_flow.c.app.state.runs, [], builder({"add.py": GOOD_ADD})

    async def dev(client, text, tools):
        seen.append(runs.task_run.get(("demo", "T-1")))
        await build(client, text, tools)

    async def reviewer(client, text, tools):
        seen.append(runs.task_run.get(("demo", "T-1")))
        await tools.review_report("approve", "ok", [])
    f.script.on["backend-dev"], f.script.on["reviewer"] = dev, reviewer
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    run = f.ok(f.post("/build/dispatch"))["started"][0]["run_id"]
    f.until(lambda: len(seen) >= 2, "the reviewer works")
    assert tid == "T-1" and set(seen) == {run}


@needs_sandbox
def test_a_stop_of_the_server_ends_the_wait_for_the_mirror_and_the_next_start_pushes_the_same_commit(forge, built, busy_mirror):
    f, flow, (tid, own) = forge.f, forge.f.c.app.state.flow, built
    waits = threading.Event()
    real, mirror_import.import_task = mirror_import.import_task, lambda *a, **k: (waits.set(), real(*a, **k))[1]
    try:
        forge.ended_again(tid)
        assert waits.wait(30)
        f.c.portal.call(flow.stop_pushes)
    finally:
        mirror_import.import_task = real
    assert [json.loads(r["args"]) for r in forge.held()] == [["demo", tid, forge.run_of(tid), own]]
    assert [x["text"] for x in f.get("/next").json()["not_pushed"]] == [task_push.SERVER_STOPPED]
    later_run_commits(forge, tid)
    busy_mirror()
    flow._stopping.clear()  # the next start
    f.c.portal.call(flow._push_task, *json.loads(forge.held()[0]["args"]))
    assert forge.branch(tid) == own and f.get("/next").json()["not_pushed"] == []


@pytest.mark.parametrize("role,task,lead,shadow,asks", [
    ("backend-dev", "T-1", False, False, True),
    ("reviewer", "T-1", False, False, False),
    ("lead", "T-1", True, False, False),
    ("backend-dev", "T-1", False, True, False),
    ("backend-dev", None, False, False, False),
])
def test_which_runs_ask_for_a_push(build_flow, monkeypatch, role, task, lead, shadow, asks):  # noqa: F811
    runs, asked = build_flow.c.app.state.runs, []
    monkeypatch.setattr(runs, "flow", SimpleNamespace(on_task_run_ended=lambda *a: asked.append(a),
                                                      on_review_run_ended=lambda *a: None))

    async def steps(live):
        pass
    monkeypatch.setattr(runs, "_finish_steps", steps)
    build_flow.c.portal.call(runs._finish, SimpleNamespace(
        project_id="demo", run_id="A-05.1", task_id=task, role_id=role, lead=lead, shadow=shadow, exit_reason=None,
        cut_by_person=False, cut_noted=False, entry=SimpleNamespace(kept_note=None)))
    assert asked == ([("demo", "T-1", "A-05.1")] if asks else [])


@needs_sandbox
def test_a_stop_of_the_server_ends_a_hanging_push_and_keeps_it(forge):
    f = forge.f
    (forge.dir / "hold1").touch()
    tid = build_one(f)[0]
    f.until((forge.dir / "held").exists, "the push hangs")
    f.c.portal.call(f.c.app.state.flow.stop_pushes)
    assert forge.rows()[-1]["code"] == "SERVER_STOPPED" and len(forge.held()) == 1 and not forge.branch(tid)
