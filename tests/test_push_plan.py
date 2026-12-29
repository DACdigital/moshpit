"""The push of the plan branch: `plan/<number>`, from the mirror. The server, the fake ssh and the mirror are those of the
task push tests; the project's repo is real, because the plan commit is read from it. Keys and tokens are FAKE."""

import hashlib
import threading

import pytest

from moshpit import audit, db, mirror, mirror_import, mirror_remote
from moshpit.integrations import plan_push
from tests.conftest import run_git
from tests.test_push_caller import needs_sandbox
from tests.test_push_task import KEY, LS_REMOTE, PUSH, URL, w  # noqa: F401  (w is a fixture)
from tests.waiting import until

PLAN = "refs/heads/plan/1"
ACTION = "forge plan push"


class Plan:
    """The `World` of the task push, autonomous, with the project's repo and a plan file committed on its main."""

    def __init__(self, w):  # noqa: F811
        self.w = w
        w.project["repo_path"] = str(w.work)
        w.sql("UPDATE project SET autonomy = 'autonomous', repo_path = ?", str(w.work))
        w.configure(branches=None, task_branches=None)
        self.sha = self.commit(".moshpit/plan.md", "plan\n")

    def commit(self, name, text):
        (self.w.work / name).parent.mkdir(exist_ok=True)
        (self.w.work / name).write_text(text)
        run_git(self.w.work, "add", "-A")
        run_git(self.w.work, "commit", "-q", "-m", "plan")
        return run_git(self.w.work, "rev-parse", "HEAD")

    def push(self, number=1, sha=None, **kw):
        return plan_push.push_plan(self.w.conn, self.w.project, number, sha or self.sha, **kw)

    def rows(self):
        return [e["detail"] for e in audit.list_events(self.w.conn, "p")[0] if e["action"] == ACTION]

    def nothing_sent(self):
        assert self.w.refs() == {"refs/heads/main": self.w.first}
        assert not any("receive-pack" in c for c in self.w.calls())


@pytest.fixture
def p(w):  # noqa: F811
    return Plan(w)


@needs_sandbox
def test_the_commit_is_pushed_as_the_plan_branch_and_main_stays(p):
    out = p.push()
    assert out == {"ok": True, "outcome": "ok", "code": "OK", "text": ""}
    assert p.w.refs() == {"refs/heads/main": p.w.first, PLAN: p.sha}
    assert run_git(p.w.mirror, "rev-parse", "refs/heads/main") == p.w.first
    assert mirror_remote.pushed_sha(p.w.data, "p", "main", remote=URL, ref=PLAN) == p.sha
    assert p.rows() == [{"number": 1, "commit": p.sha, "outcome": "ok", "code": "OK", "text": "",
                         "server_main": p.w.first}]


@needs_sandbox
def test_the_same_commit_again_is_done_and_sends_nothing(p):
    p.push()
    calls = len(p.w.calls())
    out = p.push()
    assert (out["ok"], out["code"]) == (True, "NO_NEW_COMMITS")
    assert not any("receive-pack" in c for c in p.w.calls()[calls:])


@needs_sandbox
def test_a_plan_branch_is_never_updated(p):
    p.push()
    newer = p.commit(".moshpit/more.md", "more\n")  # a fast-forward, and still refused
    out = p.push(sha=newer)
    assert (out["ok"], out["code"]) == (False, "PLAN_BRANCH_TAKEN")
    assert p.w.refs()[PLAN] == p.sha
    assert p.push(number=2, sha=newer)["code"] == "OK"
    assert p.w.refs()["refs/heads/plan/2"] == newer


@needs_sandbox
def test_a_branch_of_that_name_that_someone_else_made_is_not_touched(p):
    run_git(p.w.work, "push", "-q", str(p.w.server), f"{p.w.first}:{PLAN}")
    assert p.push()["code"] == "PLAN_BRANCH_TAKEN"
    assert p.w.refs()[PLAN] == p.w.first


@needs_sandbox
def test_a_branch_deleted_on_the_server_is_not_made_again(p):
    p.push()
    run_git(p.w.server, "update-ref", "-d", PLAN)
    assert p.push()["code"] == "BRANCH_DELETED"
    assert PLAN not in p.w.refs()


@pytest.mark.parametrize(("autonomy", "over"), [
    ("supervised", {}), ("supervised", {"task_branches": True, "branches": ["plan/*"]}),
    ("autonomous", {"task_branches": False}),
])
def test_the_push_is_off_outside_autonomous_mode_or_when_switched_off(p, autonomy, over):
    p.w.sql("UPDATE project SET autonomy = ?", autonomy)
    p.w.configure(**{"branches": None, "task_branches": None, **over})
    out = p.push()
    assert (out["ok"], out["outcome"]) == (True, "off")
    assert p.w.calls() == [] and p.rows() == []


@needs_sandbox
@pytest.mark.parametrize("branches", [["task/*", "plan/*"], ["plan/1"]])
def test_a_list_that_allows_the_plan_branch_lets_it_out(p, branches):
    p.w.configure(branches=branches, task_branches=None)
    assert p.push()["code"] == "OK"


@pytest.mark.parametrize("branches", [["task/*"], ["plan/2"], []])
def test_a_list_without_the_plan_branch_refuses_it(p, branches):
    p.w.configure(branches=branches, task_branches=None)
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "BRANCH_NOT_ALLOWED")
    assert "push.branches" in out["text"] and "plan/1" in out["text"]
    assert p.w.calls() == [] and p.rows()[0]["code"] == "BRANCH_NOT_ALLOWED"


@pytest.mark.parametrize("over", [{"remote": None}, {"key": None}, {"task_branches": "yes"}])
def test_a_wrong_push_setting_is_told_as_that_and_not_as_the_branch_list(p, over):
    p.w.configure(**{"branches": None, "task_branches": True, **over})
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "PUSH_CONFIG")
    assert "push.branches" not in out["text"] and p.w.calls() == []


@pytest.mark.parametrize("number", [0, -1, 10**9, True, "1", 1.0, None, "1/x"])
def test_a_number_that_is_not_one_is_refused(p, number):
    out = p.push(number=number)
    assert (out["ok"], out["code"]) == (False, "BAD_NUMBER")
    assert p.w.calls() == []


@pytest.mark.parametrize("number", [0, -1, 10**9, True, "1", None])
def test_the_mirror_push_takes_only_a_number(p, number):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_plan_ref(p.w.data, "p", "main", remote=URL, key=p.w.key, number=number, sha=p.sha)
    assert e.value.category == "bad_ref" and p.w.calls() == []


def test_a_plan_branch_that_is_the_main_branch_is_never_pushed(p):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_plan_ref(p.w.data, "p", "plan/3", remote=URL, key=p.w.key, number=3, sha=p.sha)
    assert e.value.category == "plan_is_main" and p.w.calls() == []
    p.w.project["main_branch"] = "plan/3"
    assert p.push(number=3)["code"] == "PLAN_IS_MAIN"
    assert p.w.calls() == []


def test_the_task_push_call_takes_no_plan_branch(p):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_remote.push_ref(p.w.data, "p", "main", remote=URL, key=p.w.key, ref=PLAN, sha=p.sha)
    assert e.value.category == "bad_ref" and p.w.calls() == []


@pytest.mark.parametrize("sha", ["main", "HEAD", "a" * 39, "refs/heads/main", None])
def test_only_a_full_commit_id_is_taken(p, sha):
    out = plan_push.push_plan(p.w.conn, p.w.project, 1, sha)
    assert (out["ok"], out["code"]) == (False, "BAD_COMMIT")
    assert p.w.calls() == []


@needs_sandbox
def test_a_commit_with_no_history_in_common_with_main_is_refused(p):
    run_git(p.w.work, "checkout", "-q", "--orphan", "other")
    other = p.commit("x.md", "x\n")
    out = p.push(sha=other)
    assert out["code"] == "NO_COMMON_HISTORY" and "for the plan branch shares no history" in out["text"]
    p.nothing_sent()


@needs_sandbox
def test_a_mirror_with_no_main_takes_nothing(p):
    run_git(p.w.mirror, "update-ref", "-d", "refs/heads/main")
    assert p.push()["code"] == "MIRROR_MAIN_UNCONFIRMED"
    p.nothing_sent()


@needs_sandbox
def test_a_credential_in_what_would_be_sent_refuses_the_push(p):
    p.commit("k.txt", f"{KEY}\n")
    p.commit("k.txt", "gone\n")
    out = p.push(sha=run_git(p.w.work, "rev-parse", "HEAD"))
    assert (out["ok"], out["code"]) == (False, "CREDENTIAL") and KEY not in out["text"]
    p.nothing_sent()


@needs_sandbox
def test_a_project_with_lfs_is_not_pushed(p):
    sha = p.commit(".gitattributes", "*.bin filter=lfs\n")
    assert p.push(sha=sha)["code"] == "LFS_PROJECT"
    p.nothing_sent()


@needs_sandbox
def test_a_server_whose_main_cannot_be_read_gets_nothing(p):
    run_git(p.w.server, "update-ref", "-d", "refs/heads/main")
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "SERVER_MAIN_UNREADABLE")
    assert not any("receive-pack" in c for c in p.w.calls())


def _stop(p, name):
    if name == "kill":
        p.w.sql("INSERT INTO start_stop (project_id, scope, stopped_at) VALUES ('p', 'project', 't')")
    else:
        p.w.sql("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')")


@pytest.mark.parametrize("name", ["kill", "pause"])
def test_a_stopped_project_sends_nothing(p, name):
    _stop(p, name)
    out = p.push()
    assert (out["ok"], out["outcome"], out["code"]) == (True, "skipped", "STOPPED")
    assert p.w.calls() == []


def test_a_server_that_is_stopping_sends_nothing(p):
    stopping = threading.Event()
    stopping.set()
    out = p.push(stopping=stopping)
    assert out["code"] == "SERVER_STOPPED" and "tries again" not in out["text"]
    assert p.w.calls() == []


def _push_while(p, change, call=LS_REMOTE):
    """The push waits at `call` (the look at the server's plan branch); `change` happens; then it goes on."""
    out, path = {}, p.w.conn.execute("PRAGMA database_list").fetchone()[2]
    (p.w.dir / f"hold{call}").touch()
    stopping = threading.Event()

    def work():
        con = db.connect(path)
        try:
            out.update(plan_push.push_plan(con, p.w.project, 1, p.sha, stopping=stopping))
        finally:
            con.close()
    t = threading.Thread(target=work, daemon=True)
    t.start()
    until((p.w.dir / "held").exists, "the push reached the network")
    change(stopping)
    p.w.release(t)
    return out


@needs_sandbox
@pytest.mark.parametrize(("change", "code"), [
    ("kill", "STOPPED"), ("pause", "STOPPED"), ("off", "SETTINGS_CHANGED"), ("server", "SERVER_STOPPED"),
])
def test_what_changes_while_the_push_waits_holds_it_back(p, change, code):
    def do(stopping):
        if change == "off":
            p.w.configure(task_branches=False)
        elif change == "server":
            stopping.set()
        else:
            _stop(p, change)
    assert _push_while(p, do)["code"] == code
    p.nothing_sent()


@needs_sandbox
def test_a_server_that_refuses_the_push_is_told(p):
    hook = p.w.server / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "REMOTE_FAILED")
    assert p.w.refs() == {"refs/heads/main": p.w.first}


@needs_sandbox
def test_a_push_that_failed_after_the_server_took_it_is_done(p):
    ssh = p.w.dir / "ssh"
    ssh.write_text(ssh.read_text().replace("*) exec git receive-pack", "*) git receive-pack").replace(
        "' ;; esac", "'; exit 1 ;; esac"))
    out = p.push()
    assert p.w.refs()[PLAN] == p.sha
    assert (out["ok"], out["code"]) == (True, "OK")


RECORD = f"refs/moshpit/pushed/{hashlib.sha256(URL.encode()).hexdigest()[:16]}/plan/1"  # of the push to `URL`
HELD = "refs/moshpit/plan/1"


def _in_the_way(p, ref):
    """A ref under `ref`: git cannot write `ref` then, also not as root."""
    run_git(p.w.mirror, "update-ref", f"{ref}/x", p.w.first)


@needs_sandbox
def test_a_push_that_cannot_be_noted_still_counts_and_says_so(p):
    _in_the_way(p, RECORD)
    out = p.push()
    assert out["code"] == "OK" and "could not note this push" in out["text"]
    assert p.w.refs()[PLAN] == p.sha


@needs_sandbox
def test_a_commit_found_on_the_server_that_cannot_be_noted_is_still_done(p):
    run_git(p.w.work, "push", "-q", str(p.w.server), f"{p.sha}:{PLAN}")
    _in_the_way(p, RECORD)
    out = p.push()
    assert (out["ok"], out["code"]) == (True, "NO_NEW_COMMITS")
    assert "could not note this push" in out["text"]


@needs_sandbox
@pytest.mark.parametrize("ref", [HELD, RECORD])
def test_a_lock_that_a_killed_git_left_does_not_stop_the_push(p, ref):
    lock = p.w.mirror / f"{ref}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    out = p.push()
    assert (out["code"], out["text"]) == ("OK", "")
    assert mirror_remote.pushed_sha(p.w.data, "p", "main", remote=URL, ref=PLAN) == p.sha


@needs_sandbox
def test_no_other_push_of_the_project_runs_during_a_plan_push(p):
    taken = threading.Event()

    def take():
        with mirror.push_lock(p.w.data, "p"):
            taken.set()

    def look(_stopping):
        threading.Thread(target=take, daemon=True).start()
        assert not taken.wait(0.5), "the lock was free while the push ran"
    assert _push_while(p, look, call=PUSH)["code"] == "OK"
    assert taken.wait(60)


def test_a_server_that_is_stopping_changes_nothing_where_the_push_is_off(p):
    p.w.sql("UPDATE project SET autonomy = 'supervised'")
    stopping = threading.Event()
    stopping.set()
    assert p.push(stopping=stopping)["outcome"] == "off"
    assert p.rows() == []


@pytest.mark.parametrize(("over", "category"), [
    ({"number": 0}, "bad_ref"), ({"number": "1"}, "bad_ref"), ({"timeout": 0}, "bad_timeout"),
    ({"sha": "main"}, "import_failed"), ({"main_branch": "trunk"}, "main_branch_changed"),
])
def test_the_import_of_a_plan_commit_refuses_what_it_cannot_take(p, over, category):
    kw = {"number": 1, "main_branch": "main", "sha": p.sha, **over}
    with pytest.raises(mirror.MirrorUnavailable) as e:
        mirror_import.import_plan(p.w.data, "p", kw.pop("number"), kw.pop("main_branch"), repo_path=p.w.work, **kw)
    assert e.value.category == category
    assert run_git(p.w.mirror, "for-each-ref", "refs/moshpit/plan") == ""


@needs_sandbox
def test_a_mirror_that_cannot_keep_the_commit_refuses(p):
    _in_the_way(p, HELD)
    out = p.push()
    assert not out["ok"] and "could not be imported" in out["text"]
    p.nothing_sent()


@needs_sandbox
def test_only_the_branch_of_that_exact_name_counts(p):
    run_git(p.w.work, "push", "-q", str(p.w.server), f"{p.w.first}:refs/heads/x/refs/heads/plan/1")
    assert p.push()["code"] == "OK"
    assert p.w.refs()[PLAN] == p.sha


@needs_sandbox
def test_a_push_that_failed_with_a_server_that_then_cannot_be_read_tells_of_the_push(p):
    hook = p.w.server / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nrm -f HEAD\nexit 1\n")  # the push ends with 1, a later look with 128
    hook.chmod(0o755)
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "REMOTE_FAILED")
    assert "exit 1," in out["text"]


@needs_sandbox
def test_a_server_that_fails_the_first_look_gets_nothing(p):
    ssh = p.w.dir / "ssh"
    ssh.write_text(ssh.read_text().replace("#!/bin/sh\n", "#!/bin/sh\nexit 1\n"))
    out = p.push()
    assert (out["ok"], out["code"]) == (False, "SERVER_MAIN_UNREADABLE")
    assert "could not be read" in out["text"]


@needs_sandbox
def test_a_server_stop_during_the_push_is_told_as_that(p):
    out = _push_while(p, lambda stopping: stopping.set(), call=PUSH)
    assert (out["ok"], out["code"]) == (True, "SERVER_STOPPED") and "tries again" not in out["text"]


@needs_sandbox
def test_a_missing_audit_row_does_not_change_what_happened(p):
    p.w.sql("CREATE TRIGGER no_audit BEFORE INSERT ON audit_event BEGIN SELECT RAISE(ABORT, 'no'); END")
    out = p.push()
    assert out["code"] == "OK" and "audit row could not be written" in out["text"]
    assert p.w.refs()[PLAN] == p.sha and not p.w.conn.in_transaction


def test_with_a_transaction_open_nothing_happens(p):
    p.w.conn.execute("UPDATE project SET name = 'x'")
    out = p.push()
    assert out["code"] == "IN_TRANSACTION" and p.w.calls() == []
    assert p.w.conn.in_transaction
    p.w.conn.rollback()
