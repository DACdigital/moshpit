"""The push of a task branch from the mirror. The server is a local bare repo behind a fake ssh, the mirror and the
database are real, and the project's own repo does not exist: the push may not need it. Keys and tokens are FAKE."""

import threading
from contextlib import contextmanager
from functools import partial

import pytest
import yaml

from moshpit import audit, db, gitsafe, mirror, mirror_import, mirror_remote, mirror_setup, push_scan, stops
from moshpit.integrations import task_push
from tests.conftest import fake_push_files, run_git
from tests.waiting import until

URL = "git@forge.invalid:org/repo.git"
BRANCH = "refs/heads/task/T-1"
KEY = "ghp_" + "a1" * 18
# Like sshd: serve the git command on the bare repo, and note each call. The call named in `hold` waits for `release`.
FAKE_SSH = """#!/bin/sh
for a; do cmd=$a; done
echo "$cmd" >> '@DIR@/calls'
n=$(wc -l < '@DIR@/calls')
if [ -e "@DIR@/hold$n" ]; then
  touch '@DIR@/held'
  i=0
  while [ ! -e '@DIR@/release' ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i+1)); done
fi
case "$cmd" in git-upload-pack*) exec git upload-pack '@BARE@' ;; *) exec git receive-pack '@BARE@' ;; esac
"""
SERVER_MAIN, LS_REMOTE, PUSH = 1, 2, 3  # the calls of one push, in order


class World:
    """`work` is a scratch repo the test commits in: main as the project has it, and the branch of T-1."""

    def __init__(self, tmp_path, work, conn, data, monkeypatch):
        self.work, self.conn, self.data, self.dir = work, conn, data, tmp_path / "forge"
        self.dir.mkdir()
        self.server = self.dir / "server.git"
        run_git(self.dir, "init", "-q", "--bare", "-b", "main", str(self.server))
        ssh = self.dir / "ssh"
        ssh.write_text(FAKE_SSH.replace("@DIR@", str(self.dir)).replace("@BARE@", str(self.server)))
        ssh.chmod(0o755)
        monkeypatch.setattr(gitsafe, "SSH", str(ssh))  # the runner's test seam
        self.key = fake_push_files(self.dir, data, "p")
        self.project = {"id": "p", "repo_path": str(tmp_path / "no-such-repo"), "main_branch": "main"}
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p','u','P',?,'t')",
                     (self.project["repo_path"],))
        conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
                     " VALUES ('p','T-1','ut','P-1','t','building','task/T-1','po','t')")
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                     " VALUES ('p','R-1','ur','A-1','build','finished','t','t')")
        conn.commit()
        self.first = run_git(work, "rev-parse", "main")
        self.serve("main")
        self.mirror = mirror.create(data, "p", "main", repo_path=None)
        self.in_mirror("refs/heads/main", self.first)
        self.configure()

    def configure(self, **over):
        cfg = {"remote": URL, "key": self.key, "branches": ["task/*"], "task_branches": True, **over}
        cfg = {k: v for k, v in cfg.items() if v is not None}
        (self.data / "integrations.yaml").write_text(yaml.safe_dump({"p": {"push": cfg}}))

    def sql(self, text, *args):
        self.conn.execute(text, args)
        self.conn.commit()

    def commit(self, files, msg="work"):
        for name, content in files.items():
            (self.work / name).write_text(content)
        run_git(self.work, "add", "-A")
        run_git(self.work, "commit", "-q", "--allow-empty", "-m", msg)
        return run_git(self.work, "rev-parse", "HEAD")

    def start(self):
        """The task starts at main as it is now."""
        self.sql("UPDATE task SET base_commit = ?", run_git(self.work, "rev-parse", "main"))
        run_git(self.work, "checkout", "-q", "-B", "task/T-1", "main")

    def task(self, files=None, msg="task work"):
        """The task starts, makes one commit, and moshpit imports it."""
        self.start()
        return self.imported(self.commit(files or {"t.txt": "task\n"}, msg))

    def in_mirror(self, ref, sha):
        run_git(self.mirror, "-c", "protocol.file.allow=always", "fetch", "-q", "--no-tags", str(self.work), sha)
        run_git(self.mirror, "update-ref", ref, sha)

    def imported(self, sha):
        self.in_mirror(BRANCH, sha)
        return sha

    def serve(self, branch):
        """The server gets a branch of `work`, by a merge or a person there."""
        run_git(self.work, "push", "-q", "-f", str(self.server), f"{branch}:refs/heads/{branch}")
        return run_git(self.server, "rev-parse", branch)

    def refs(self):
        return dict(reversed(line.split()) for line in
                    run_git(self.server, "for-each-ref", "--format=%(objectname) %(refname)").splitlines())

    def calls(self):
        log = self.dir / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def push(self, sha=None, *, task="T-1", run="R-1", conn=None):
        sha = sha or run_git(self.mirror, "rev-parse", BRANCH)
        return task_push.push_task_branch(conn or self.conn, self.project, task, run_id=run, sha=sha)

    def push_in_a_thread(self, hold=None):
        """A push on a connection of its own; with `hold`, returns once that call hangs on the network."""
        out = {}
        if hold:
            (self.dir / f"hold{len(self.calls()) + hold}").touch()

        def work():
            con = db.connect(self.conn.execute("PRAGMA database_list").fetchone()[2])
            try:
                out.update(self.push(conn=con))
            finally:
                con.close()
        t = threading.Thread(target=work, daemon=True)
        t.start()
        if hold:
            until((self.dir / "held").exists, "the push reached the network")
        return t, out

    def release(self, *threads):
        (self.dir / "release").touch()
        for t in threads:
            t.join(60)
            assert not t.is_alive()

    def rows(self):
        return [e["detail"] for e in audit.list_events(self.conn, "p")[0] if e["action"] == "forge push"]


@pytest.fixture
def w(tmp_path, repo, conn, data_dir, monkeypatch):
    return World(tmp_path, repo, conn, data_dir, monkeypatch)


def test_the_imported_commit_is_pushed_as_the_task_branch_and_nothing_else(w):
    run_git(w.work, "tag", "v9")
    sha = w.task()
    out = w.push()
    assert out == {"ok": True, "outcome": "ok", "code": "OK", "text": "", "first": True}
    assert w.refs() == {"refs/heads/main": w.first, BRANCH: sha}
    assert mirror_remote.pushed_sha(w.data, "p", "main", remote=URL, ref=BRANCH) == sha
    assert w.rows() == [{"task": "T-1", "run": "R-1", "commit": sha, "outcome": "ok", "code": "OK", "text": "",
                         "server_main": w.first}]


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize("flag", [None, False])
def test_the_push_is_off_unless_the_flag_is_set(w, flag):
    w.task()
    w.configure(task_branches=flag)
    assert w.push()["outcome"] == "off"
    (w.data / "integrations.yaml").unlink()
    assert w.push()["outcome"] == "off"
    assert w.calls() == [] and w.rows() == []


@pytest.mark.parametrize(("over", "outcome", "code"), [
    *(({"task_branches": v}, "refused", "PUSH_CONFIG") for v in ("yes", "true", 1, 0, [])),
    ({"remote": None}, "refused", "PUSH_CONFIG"), ({"key": None}, "refused", "PUSH_CONFIG"),
    ({"branches": ["task*"]}, "failed", "PUSH_CONFIG"), ({"branches": "task/*"}, "failed", "PUSH_CONFIG"),
    ({"remote": "https://x@forge.invalid/r.git"}, "refused", "PUSH_CONFIG"),
    ({"key": "/no/such/key"}, "refused", "PUSH_CONFIG"), ({"key": "~no-such-user-fake/k"}, "refused", "PUSH_CONFIG"),
    ({"branches": ["main"]}, "skipped", "BRANCH_NOT_ALLOWED"), ({"branches": None}, "skipped", "BRANCH_NOT_ALLOWED"),
], ids=str)
def test_settings_that_do_not_allow_the_push_stop_it_before_the_network(w, over, outcome, code):
    w.task()
    w.configure(**over)
    out = w.push()
    assert (out["outcome"], out["code"]) == (outcome, code), out
    assert w.calls() == [] and [r["code"] for r in w.rows()] == [code]
    assert "no/such/key" not in out["text"] and "x@" not in out["text"]


def test_a_config_that_cannot_be_read_is_failed_and_named(w):
    w.task()
    (w.data / "integrations.yaml").write_bytes(b"p:\n  push: \xff\xfe\x00bad\n")
    out = w.push()
    assert (out["outcome"], out["code"]) == ("failed", "PUSH_CONFIG") and "integrations.yaml" in out["text"]
    assert w.calls() == []


def use_lfs(work, tmp_path, monkeypatch, where):
    """git-lfs in one of the places that count."""
    if where == "include.path":  # set in a file the project's config pulls in
        (tmp_path / "lfs.cfg").write_text('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n')
        run_git(work, "config", where, str(tmp_path / "lfs.cfg"))
    elif where == "worktree config":
        run_git(work, "config", "extensions.worktreeConfig", "true")
        run_git(work, "config", "--worktree", "filter.lfs.clean", "git-lfs clean -- %f")
    elif where == "info/attributes":
        (work / ".git/info/attributes").write_text("*.bin filter=lfs\n")
    elif where == "the task branch":  # only here, not on main
        (work / "sub").mkdir()
        (work / "sub/.gitattributes").write_text("*.bin filter=lfs\n")
        run_git(work, "add", "-A")
        run_git(work, "commit", "-qm", "attributes")
    elif where == "the sent commit":  # the branch no longer names lfs
        use_lfs(work, tmp_path, monkeypatch, "the task branch")
        sent = run_git(work, "rev-parse", "HEAD")
        run_git(work, "rm", "-q", "sub/.gitattributes")
        run_git(work, "commit", "-qm", "attributes gone")
        return sent
    else:
        run_git(work, "config", "filter.lfs.process", "git-lfs filter-process")
        if where == "inherited GIT_CONFIG":  # it would make git read that file and no other
            (tmp_path / "empty.cfg").write_text("")
            monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "empty.cfg"))


@pytest.mark.parametrize("where", ["config", "include.path", "worktree config", "inherited GIT_CONFIG",
                                   "info/attributes", "the task branch", "the sent commit"])
def test_a_project_that_uses_git_lfs_is_not_pushed(w, tmp_path, monkeypatch, where):
    w.start()
    w.project["repo_path"] = str(w.work)
    if where in ("the task branch", "the sent commit"):
        sent = use_lfs(w.work, tmp_path, monkeypatch, where) or run_git(w.work, "rev-parse", "HEAD")
        sha = w.imported(sent)
    else:
        sha = w.imported(w.commit({"t.txt": "task\n"}))
        use_lfs(w.work, tmp_path, monkeypatch, where)
    out = w.push(sha)
    assert (out["outcome"], out["code"]) == ("refused", "LFS_PROJECT") and "git-lfs" in out["text"]
    assert w.calls() == [] and BRANCH not in w.refs()
    assert [t["id"] for t in task_push.not_pushed(w.conn, "p")] == ["T-1"]  # the project page lists it


@pytest.mark.parametrize("config", ["[broken\n", "[attr]\n\ttree = HEAD\n"], ids=["broken", "attr.tree"])
def test_a_project_whose_git_lfs_use_cannot_be_told_is_not_pushed(w, config):
    w.task()
    w.project["repo_path"] = str(w.work)
    with (w.work / ".git" / "config").open("a") as f:
        f.write(config)
    assert not w.push()["ok"] and w.calls() == []


def test_a_host_key_nobody_confirmed_stops_the_push(w):
    w.task()
    (w.data / "known_hosts" / "p").unlink()
    out = w.push()
    assert (out["outcome"], out["code"]) == ("refused", "HOST_NOT_CONFIRMED") and "a person must" in out["text"]
    assert w.calls() == []


# ---------------------------------------------------------------- the task and a person's stop


@pytest.mark.parametrize(("status", "outcome"), [
    ("building", "ok"), ("review", "ok"), ("stuck", "ok"), ("done", "skipped"), ("cancelled", "skipped"),
    ("ready", "skipped"), ("spec", "skipped"), ("backlog", "skipped")])
def test_only_a_task_under_work_is_pushed(w, status, outcome):
    w.task()
    w.sql("UPDATE task SET status = ?", status)
    assert w.push()["outcome"] == outcome
    assert (BRANCH in w.refs()) is (outcome == "ok")


STOPS = {
    "run": ("UPDATE run SET exit_reason = 'stopped'", "UPDATE run SET exit_reason = NULL", "Not pushed: the last run was stopped"),
    "kill": ("INSERT INTO start_stop VALUES ('p','project','t')", "DELETE FROM start_stop",
             "Not pushed: the project is stopped. Start the lead to push again."),
    "pause": ("INSERT INTO dispatch_state VALUES ('p','po','why','t')", "DELETE FROM dispatch_state", "paused"),
    "hold": ("INSERT INTO dispatch_hold VALUES ('p','T-1','po','why','t')", "DELETE FROM dispatch_hold", "holds this task"),
}


@pytest.mark.parametrize(("stop", "lift", "says"), STOPS.values(), ids=STOPS)
def test_nothing_leaves_while_a_persons_stop_holds(w, stop, lift, says):
    sha = w.task()
    w.sql(stop)
    out = w.push()
    assert (out["outcome"], out["code"]) == ("skipped", "STOPPED") and says in out["text"]
    assert w.calls() == []
    w.sql(lift)
    assert w.push()["outcome"] == "ok" and w.refs()[BRANCH] == sha


def test_a_push_held_by_kill_is_told_once_per_kill_and_goes_out_after_the_lead_starts(w):
    """Kill the amps also stops the runs, so the Kill is named and not the stopped run."""
    text = "Not pushed: the project is stopped. Start the lead to push again."
    w.task()
    stops.stop(w.conn, "p", stops.PROJECT)
    w.sql("UPDATE run SET exit_reason = 'stopped'")
    outs = [w.push(), w.push()]
    sha = w.imported(w.commit({"t.txt": "more\n"}))
    outs.append(w.push())
    assert [(o["code"], o["text"], o["first"]) for o in outs] == [("STOPPED", text, n == 0) for n in range(3)]
    assert [r["text"] for r in w.rows()] == [text] and w.calls() == []

    stops.lift(w.conn, "p")  # the lead is started; a run that was not stopped has the commit
    w.sql("UPDATE run SET exit_reason = NULL")
    assert w.push()["outcome"] == "ok" and w.refs()[BRANCH] == sha

    stops.stop(w.conn, "p", stops.PROJECT)
    w.conn.commit()
    again = w.push()
    assert (again["text"], again["first"]) == (text, True)
    assert [r["code"] for r in w.rows()] == ["STOPPED", "OK", "STOPPED"]


def test_after_a_kill_the_held_commits_are_checked_when_they_go_out(w):
    w.start()
    w.imported(w.commit({"a.txt": f"{KEY}\n"}))
    stops.stop(w.conn, "p", stops.PROJECT)
    w.conn.commit()
    assert w.push()["code"] == "STOPPED"
    stops.lift(w.conn, "p")
    w.conn.commit()
    assert w.push()["code"] == "CREDENTIAL" and BRANCH not in w.refs()


def test_a_stop_of_something_else_does_not_hold_the_push(w):
    w.task()
    w.sql("INSERT INTO start_stop VALUES ('p','lead','t')")
    w.sql("INSERT INTO dispatch_hold VALUES ('p','T-2','po','why','t')")
    w.sql("INSERT INTO dispatch_state VALUES ('p',NULL,NULL,NULL)")
    assert w.push()["outcome"] == "ok"


def test_the_work_of_a_failed_run_is_pushed(w):
    sha = w.task()
    w.sql("UPDATE run SET status = 'failed', exit_reason = 'crashed'")
    assert w.push()["outcome"] == "ok" and w.refs()[BRANCH] == sha


@pytest.mark.parametrize("who", [{"task": "T-9"}, {"run": "R-9"}], ids=["task", "run"])
def test_an_unknown_task_or_run_is_refused(w, who):
    w.task()
    assert w.push(**who)["code"] == "UNKNOWN_RUN"
    assert w.calls() == []


def test_a_kill_while_the_push_waits_its_turn_lets_nothing_leave(w):
    w.task()
    with mirror.push_lock(w.data, "p"):
        t, out = w.push_in_a_thread()
        t.join(0.5)
        assert t.is_alive(), "the push did not wait for the push lock"
        stops.stop(w.conn, "p", stops.PROJECT)
        w.conn.commit()
    t.join(60)
    assert out["code"] == "STOPPED" and w.calls() == []


LATE = {**{name: (stop, "STOPPED") for name, (stop, _, _) in STOPS.items()},
        "done": ("UPDATE task SET status = 'done'", "TASK_STATUS"), "flag": (None, "SETTINGS_CHANGED")}


@pytest.mark.parametrize("call", [SERVER_MAIN, LS_REMOTE], ids=["server-main", "ls-remote"])
@pytest.mark.parametrize(("change", "code"), LATE.values(), ids=LATE)
def test_a_stop_while_the_push_asks_the_server_lets_nothing_leave(w, call, change, code):
    w.task()
    t, out = w.push_in_a_thread(hold=call)
    if change:
        w.sql(change)
    else:
        w.configure(task_branches=False)
    w.release(t)
    assert (out["outcome"], out["code"]) == ("skipped", code)
    assert w.refs() == {"refs/heads/main": w.first} and not [c for c in w.calls() if "receive-pack" in c]


@pytest.mark.parametrize(("change", "code"), LATE.values(), ids=LATE)
def test_a_stop_while_the_push_waits_for_the_mirror_lets_nothing_leave(w, monkeypatch, change, code):
    """An import can hold the mirror's locks for minutes. The change comes as the last local step gives them back."""
    w.task()
    pushing, changed = [], []
    real_push, real_opened = mirror_remote.push_ref, mirror.opened

    def push_ref(*a, **k):
        pushing.append(1)
        return real_push(*a, **k)

    @contextmanager
    def opened(*a):
        with real_opened(*a) as m:
            yield m
        if pushing and not changed:
            changed.append(1)
            w.sql(change) if change else w.configure(task_branches=False)
    monkeypatch.setattr(mirror_remote, "push_ref", push_ref)
    monkeypatch.setattr(mirror, "opened", opened)
    out = w.push()
    assert changed and (out["outcome"], out["code"]) == ("skipped", code)
    assert w.refs() == {"refs/heads/main": w.first} and not [c for c in w.calls() if "receive-pack" in c]


# ---------------------------------------------------------------- what the push would send


def secret_in_a_plan(w):
    w.commit({"plan.md": f"use {KEY}\n"})
    w.commit({"plan.md": "clean\n"})
    w.task()


def secret_in_an_earlier_task(w):
    run_git(w.work, "checkout", "-q", "-b", "task/T-0")
    w.commit({"old.txt": f"{KEY}\n"})
    w.commit({"old.txt": "clean\n"})
    run_git(w.work, "checkout", "-q", "main")
    run_git(w.work, "merge", "-q", "--no-ff", "-m", "merge T-0", "task/T-0")
    w.task()


def secret_only_in_a_merge(w):
    run_git(w.work, "checkout", "-q", "-b", "side")
    w.commit({"side.txt": "side\n"})
    run_git(w.work, "checkout", "-q", "main")
    w.commit({"main.txt": "main\n"})
    run_git(w.work, "merge", "-q", "--no-ff", "--no-commit", "side")
    w.commit({"side.txt": f"{KEY}\n"}, "merge side")
    w.commit({"side.txt": "clean\n"})
    w.task()


def secret_added_then_removed(w):
    w.start()
    w.commit({"a.txt": f"{KEY}\n"})
    w.imported(w.commit({"a.txt": "clean\n"}))


def secret_in_the_mirrors_own_main(w):
    """A person confirmed a main that is ahead of the server's: it is still scanned."""
    w.commit({"a.txt": f"{KEY}\n"})
    w.in_mirror("refs/heads/main", w.commit({"a.txt": "clean\n"}))
    w.task()


SECRETS = [secret_in_a_plan, secret_in_an_earlier_task, secret_only_in_a_merge, secret_added_then_removed,
           secret_in_the_mirrors_own_main]


@pytest.mark.parametrize("plant", SECRETS, ids=lambda f: f.__name__)
def test_a_credential_in_any_commit_that_would_leave_refuses_the_push(w, plant):
    plant(w)
    before = w.refs()
    bad = next(c for c in run_git(w.work, "rev-list", "HEAD").split() if KEY in run_git(w.work, "show", "-m", c)
               and f"+{KEY}" in run_git(w.work, "show", "-m", c).replace("+use ", "+"))
    out = w.push()
    assert (out["outcome"], out["code"]) == ("refused", "CREDENTIAL"), out
    assert "GitHub token" in out["text"] and bad[:12] in out["text"]
    assert KEY not in str([out, w.rows()])
    assert w.refs() == before


@pytest.mark.parametrize(("count", "says"), [
    (1, "It also contains 1 commit from main that is not on the server yet."),
    (3, "It also contains 3 commits from main that are not on the server yet.")])
def test_clean_commits_of_main_go_along_and_are_counted(w, count, says):
    for n in range(count):
        w.commit({"plan.md": f"{n}\n"})
    sha = w.task()
    out = w.push()
    assert (out["outcome"], out["text"]) == ("ok", says) and w.refs()[BRANCH] == sha


def someone_pushes_to_main(w):
    """The server's main gets a commit the project does not have."""
    here = run_git(w.work, "branch", "--show-current")
    run_git(w.work, "checkout", "-q", "-b", "theirs", w.first)
    theirs = w.commit({"theirs.txt": "x\n"})
    run_git(w.work, "push", "-q", str(w.server), "theirs:refs/heads/main")
    run_git(w.work, "checkout", "-q", here)
    return theirs


def test_a_newer_main_on_the_server_means_an_older_base_and_no_exact_count(w):
    w.task()
    assert w.push()["outcome"] == "ok"  # now the first commit is known as the server's main
    someone_pushes_to_main(w)
    run_git(w.work, "checkout", "-q", "main")
    w.commit({"plan.md": "x\n"})
    run_git(w.work, "checkout", "-q", "task/T-1")
    run_git(w.work, "merge", "-q", "-m", "take main", "main")
    w.sql("UPDATE task SET base_commit = ?", run_git(w.work, "rev-parse", "main"))
    sha = w.imported(run_git(w.work, "rev-parse", "HEAD"))
    out = w.push()
    assert out["text"] == "It also contains up to 1 commit from main that is not on the server yet."
    assert w.refs()[BRANCH] == sha


def test_with_no_known_commit_of_the_servers_main_the_whole_history_is_checked(w):
    someone_pushes_to_main(w)
    w.task()
    out = w.push()
    assert out["outcome"] == "ok" and out["text"] == "It may also contain commits from main that are not on the server yet."


def test_a_credential_in_old_history_is_found_when_no_server_commit_is_known(w):
    w.commit({"a.txt": f"{KEY}\n"})
    w.first = w.commit({"a.txt": "clean\n"})
    w.in_mirror("refs/heads/main", w.first)
    someone_pushes_to_main(w)
    w.task()
    assert w.push()["code"] == "CREDENTIAL" and BRANCH not in w.refs()


@pytest.mark.parametrize("setup_again", [True, False])
def test_after_main_was_rewritten_on_the_server_the_old_commits_are_checked_once_setup_ran_again(w, setup_again):
    """A key was on the server's main and a person took it out by rewriting main. A task that started before that still
    has the key in its history. Without a new setup moshpit can take the old main for known there: the README says so."""
    bad = w.commit({"a.txt": f"{KEY}\n"})
    old = w.commit({"a.txt": "clean\n"})
    w.serve("main")
    w.in_mirror("refs/heads/main", old)
    assert mirror_remote.server_main(w.data, "p", "main", remote=URL, key=w.key).base == old  # as an earlier push did
    w.task()
    run_git(w.work, "checkout", "-q", "main")
    run_git(w.work, "reset", "-q", "--hard", w.first)
    w.commit({"a.txt": "clean\n"}, "main without the key")
    rewritten = w.serve("main")
    if setup_again:
        assert mirror_setup.setup(w.conn, w.data, "p", "main", repo_path=w.project["repo_path"], remote=URL,
                                  key=w.key) == mirror_setup.Outcome("ready", old)
    out = w.push()
    if setup_again:
        assert (out["outcome"], out["code"]) == ("refused", "CREDENTIAL") and bad[:12] in out["text"]
        assert w.refs() == {"refs/heads/main": rewritten} and KEY not in str([out, w.rows()])
    else:
        assert out["outcome"] == "ok"


@pytest.mark.parametrize("known", [True, False])
def test_too_much_to_check_is_refused_and_an_unknown_server_main_is_named_as_the_cause(w, monkeypatch, known):
    if not known:
        someone_pushes_to_main(w)
    w.commit({"plan.md": "x\n"})
    w.task()
    monkeypatch.setattr(push_scan, "find_credential", partial(push_scan.find_credential, max_commits=1))
    out = w.push()
    assert out["outcome"] == "refused" and out["code"] == ("SCAN_FAILED" if known else "HISTORY_TOO_LARGE")
    assert ("knows no commit of the server's main" in out["text"]) is not known
    assert BRANCH not in w.refs()


def test_a_whole_history_that_takes_too_long_to_check_names_the_same_cause(w, monkeypatch):
    someone_pushes_to_main(w)
    w.task()
    monkeypatch.setattr(push_scan, "TIME_LIMIT_S", 0)
    out = w.push()
    assert (out["outcome"], out["code"]) == ("refused", "HISTORY_TOO_LARGE") and BRANCH not in w.refs()


def test_a_start_commit_that_is_not_in_the_branch_gives_no_count(w):
    w.task()
    w.sql("UPDATE task SET base_commit = ?", "0" * 40)
    assert "may also contain" in w.push()["text"]


# ---------------------------------------------------------------- the server


def test_a_server_whose_main_cannot_be_read_refuses_the_push(w):
    w.task()
    run_git(w.server, "update-ref", "-d", "refs/heads/main")
    out = w.push()
    assert (out["outcome"], out["code"]) == ("refused", "SERVER_MAIN_UNREADABLE"), out
    assert w.refs() == {}


@pytest.mark.parametrize(("call", "outcome", "code"), [
    (SERVER_MAIN, "refused", "SERVER_MAIN_UNREADABLE"), (LS_REMOTE, "failed", "REMOTE_FAILED"),
    (PUSH, "failed", "REMOTE_FAILED")], ids=["server-main", "ls-remote", "push"])
def test_a_call_that_fails_is_reported_without_the_servers_text(w, monkeypatch, caplog, call, outcome, code):
    w.task()
    (w.dir / "calls").touch()
    real = w.dir / "ssh"
    bad = w.dir / "bad" / "ssh"  # git probes a program with another name with -G
    bad.parent.mkdir()
    bad.write_text(f"#!/bin/sh\nif [ $(wc -l < '{w.dir}/calls') -eq {call - 1} ]; then\n"
                   f"echo 'fatal: {KEY} at {URL}' >&2; exit 7; fi\nexec '{real}' \"$@\"\n")
    bad.chmod(0o755)
    monkeypatch.setattr(gitsafe, "SSH", str(bad))
    out = w.push()
    assert (out["outcome"], out["code"]) == (outcome, code) and "exit 128, id " in out["text"]
    said = str([out, w.rows(), caplog.text])
    assert KEY not in said and "forge.invalid" not in said and str(w.dir) not in said
    assert BRANCH not in w.refs() and mirror_remote.pushed_sha(w.data, "p", "main", remote=URL, ref=BRANCH) is None


def test_a_commit_the_server_already_has_is_not_pushed_again(w):
    sha = w.task()
    w.serve("task/T-1")
    for _ in range(2):
        out = w.push()
        assert (out["ok"], out["outcome"], out["code"]) == (True, "skipped", "NO_NEW_COMMITS")
    assert not [c for c in w.calls() if "receive-pack" in c]
    assert mirror_remote.pushed_sha(w.data, "p", "main", remote=URL, ref=BRANCH) == sha


def test_the_next_commit_follows_on_the_same_branch(w):
    w.task()
    w.push()
    sha = w.imported(w.commit({"t.txt": "more\n"}))
    assert w.push()["outcome"] == "ok" and w.refs()[BRANCH] == sha


@pytest.mark.parametrize("known", [True, False], ids=["the mirror has it", "the mirror does not have it"])
def test_a_branch_with_another_commit_on_the_server_is_never_overwritten(w, known):
    w.start()
    theirs = w.commit({"theirs.txt": "x\n"})
    w.serve("task/T-1")
    if known:
        w.imported(theirs)
    run_git(w.work, "reset", "-q", "--hard", "main")
    w.task()
    out = w.push()
    assert (out["outcome"], out["code"]) == ("refused", "NOT_FAST_FORWARD") and w.refs()[BRANCH] == theirs


def test_a_branch_deleted_on_the_server_stays_deleted_and_the_person_is_told_once(w):
    w.task()
    w.push()
    run_git(w.server, "update-ref", "-d", BRANCH)
    outs = [w.push(), w.push()]
    assert [(o["outcome"], o["code"], o["first"]) for o in outs] == [
        ("refused", "BRANCH_DELETED", True), ("refused", "BRANCH_DELETED", False)]
    assert "was deleted on the server" in outs[0]["text"] and BRANCH not in w.refs()


def test_a_second_credential_in_another_commit_is_news(w):
    w.start()
    w.imported(w.commit({"a.txt": f"{KEY}\n"}))
    outs = [w.push(), w.push()]
    run_git(w.work, "reset", "-q", "--hard", "main")
    w.imported(w.commit({"b.txt": f"{KEY}\n"}))
    outs.append(w.push())
    assert [(o["code"], o["first"]) for o in outs] == [("CREDENTIAL", True), ("CREDENTIAL", False), ("CREDENTIAL", True)]


def test_a_branch_pushed_to_another_server_does_not_count_as_deleted_here(w):
    sha = w.task()
    assert w.push()["code"] == "OK"
    run_git(w.server, "update-ref", "-d", BRANCH)  # the new server has no such branch
    w.configure(remote="git@forge.invalid:org/moved.git")
    assert w.push()["code"] == "OK" and w.refs()[BRANCH] == sha



def test_a_delete_after_the_merge_waits_for_a_push_under_way_and_no_branch_is_left(w):
    w.task()
    t, out = w.push_in_a_thread(hold=PUSH)
    w.sql("UPDATE task SET status = 'done'")
    deleted = threading.Event()

    def delete():
        with mirror.push_lock(w.data, "p"):
            run_git(w.server, "update-ref", "-d", BRANCH)
            deleted.set()
    d = threading.Thread(target=delete, daemon=True)
    d.start()
    assert not deleted.wait(0.5), "the delete did not wait for the push"
    w.release(t, d)
    assert out["outcome"] == "ok" and BRANCH not in w.refs()
    assert w.push()["code"] == "TASK_STATUS" and BRANCH not in w.refs()


@pytest.mark.parametrize("call", [SERVER_MAIN, LS_REMOTE, PUSH], ids=["server-main", "ls-remote", "push"])
def test_a_hanging_push_holds_no_repo_lock_and_no_database_lock(w, call):
    w.task()
    t, out = w.push_in_a_thread(hold=call)
    w.conn.execute("PRAGMA busy_timeout = 0")
    done = threading.Event()

    def take():
        with mirror.locks(w.data, "p"):
            done.set()
    threading.Thread(target=take, daemon=True).start()
    try:
        assert done.wait(20), "the repo lock is held over the network"
        db.begin_write(w.conn)
        w.conn.rollback()
        assert t.is_alive()
    finally:
        w.release(t)
    assert out["outcome"] == "ok"


# ---------------------------------------------------------------- the mirror


def no_mirror(w):
    w.mirror.rename(w.dir / "gone")


def broken_mirror(w):
    (w.mirror / "config").write_text("[core]\n\tbare = true\n")


def no_main(w):
    run_git(w.mirror, "update-ref", "-d", "refs/heads/main")


def main_waits(w):
    run_git(w.mirror, "update-ref", mirror_import.HOLDING, w.first)


def not_imported(w):
    run_git(w.mirror, "update-ref", "-d", BRANCH)


def moved_on(w):
    w.imported(w.commit({"t.txt": "newer\n"}))


@pytest.mark.parametrize(("change", "outcome", "code"), [
    (no_mirror, "refused", "NEEDS_MIRROR"), (broken_mirror, "refused", "MIRROR_UNAVAILABLE"),
    (no_main, "refused", "MIRROR_MAIN_UNCONFIRMED"), (main_waits, "refused", "MIRROR_MAIN_UNCONFIRMED"),
    (not_imported, "refused", "MIRROR_UNAVAILABLE"), (moved_on, "skipped", "MOVED")], ids=lambda v: getattr(v, "__name__", None))
def test_a_mirror_that_is_not_ready_stops_the_push_before_the_network(w, change, outcome, code):
    sha = w.task()
    change(w)
    out = w.push(sha)
    assert (out["outcome"], out["code"]) == (outcome, code), out
    assert w.calls() == [] and str(w.data) not in out["text"]


@pytest.mark.parametrize("task", ["x:main", "../x", "a/b", "", "-x", "a b", "x.lock", "*"])
def test_an_odd_task_id_moves_nothing(w, task):
    w.task()
    w.sql("UPDATE task SET id = ?", task)
    out = w.push(task=task)
    assert out["ok"] is False or out["code"] == "BRANCH_NOT_ALLOWED"
    assert w.calls() == []


# ---------------------------------------------------------------- the report


def test_a_push_that_worked_stays_ok_when_moshpit_cannot_note_it(w, monkeypatch):
    sha = w.task()

    def boom(*a, **k):
        raise mirror_remote.RemoteUnavailable("git_failed")
    monkeypatch.setattr(mirror_remote, "set_pushed", boom)
    out = w.push()
    assert out["outcome"] == "ok" and "could not note this push" in out["text"] and w.refs()[BRANCH] == sha


def test_a_push_that_worked_stays_ok_when_the_audit_row_cannot_be_written(w, monkeypatch, caplog):
    sha = w.task()

    def boom(*a, **k):
        raise RuntimeError(f"disk full {KEY}")
    monkeypatch.setattr(audit, "record", boom)
    out = w.push()
    assert out["outcome"] == "ok" and "audit row could not be written (RuntimeError)" in out["text"]
    assert KEY not in str(out) + caplog.text and "RuntimeError" in caplog.text
    assert w.refs()[BRANCH] == sha and not w.conn.in_transaction


def test_an_unexpected_error_is_failed_and_names_only_its_type(w, monkeypatch):
    w.task()

    def boom(*a, **k):
        raise RuntimeError(f"{w.data} {KEY}")
    monkeypatch.setattr(push_scan, "find_credential", boom)
    out = w.push()
    assert (out["outcome"], out["code"], out["text"]) == ("failed", "FAILED", "the push failed (RuntimeError)")
    assert BRANCH not in w.refs() and len(w.rows()) == 1


def test_an_open_transaction_of_the_caller_is_kept_and_nothing_is_pushed(w):
    w.task()
    w.conn.execute("BEGIN")
    w.conn.execute("UPDATE task SET title = 'mine'")
    out = w.push()
    assert (out["outcome"], out["code"]) == ("failed", "IN_TRANSACTION")
    assert w.conn.in_transaction and w.calls() == []
    w.conn.rollback()


def test_a_rewritten_branch_says_why_it_is_not_pushed(w):
    w.task()
    assert w.push()["code"] == "OK"
    pushed = w.refs()[BRANCH]
    w.project["repo_path"] = str(w.work)
    run_git(w.work, "commit", "-q", "--amend", "-m", "rewritten")
    out = w.push(run_git(w.work, "rev-parse", "HEAD"))
    assert (out["outcome"], out["code"]) == ("refused", "NOT_FAST_FORWARD"), out
    assert "rewritten" in out["text"] and "is not replaced" in out["text"] and w.refs()[BRANCH] == pushed
    assert [t["text"] for t in task_push.not_pushed(w.conn, "p")] == [out["text"]]  # the project page lists it


@pytest.mark.parametrize(("git_remote", "push", "told"), [
    (False, {}, False), (None, {}, True), ("no git", {}, True), ("broken", {}, True), (True, {}, True), (False, {"remote": URL}, True), (False, {"task_branches": True}, True)],
    ids=["no remote at all", "the repo cannot be read", "not a git repo", "git cannot read it", "the repo has one", "push.remote is set", "switched on"])
def test_a_project_without_a_remote_is_not_told_that_its_branches_are_not_pushed(w, git_remote, push, told):
    repo = {None: w.dir / "gone", "no git": w.dir}.get(git_remote, w.work)  # w.dir is a plain folder
    w.sql("UPDATE project SET autonomy = 'autonomous', repo_path = ?", str(repo))
    if git_remote == "broken":
        (w.work / ".git" / "config").write_text("[core\n")
    if git_remote is True:
        run_git(w.work, "remote", "add", "origin", URL)
    (w.data / "integrations.yaml").write_text(yaml.safe_dump({"p": {"push": push}}))
    titles = [n["title"] for n in task_push.not_pushed(w.conn, "p")]
    assert titles == (["Task branches are not pushed yet"] if told else [])
