"""A merge never replaces files that git does not track. Real repositories; each refusal leaves every file as it was."""

import json
import os
import stat
import subprocess
import threading

import pytest

from moshpit import audit, db
from moshpit.flow import merge
from moshpit.gates.errors import GateError
from tests.command_store import set_command
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.raised_gates import open_gate
from tests.test_flow import build_flow, build_one, flow, manual  # noqa: F401  (fixtures and helper)
from tests.test_merge_result import approved_one
from tests.waiting import hold_open

FILE, LINK, SUBMODULE = "100644", "120000", "160000"
IGNORED = ".env\n/cache/\n/.worktrees/\n/build/\n/blocked\n/link\n*.log\n"


class Bus:
    def publish(self, *a, **k):
        pass


def commit(repo, ref, base, entries):
    """Point `ref` at a commit on top of `base` with `entries`: {path: (mode, content) or None to delete}. Made with a
    scratch index, so the checkout does not change and any path or type is possible."""
    env = os.environ | {"GIT_INDEX_FILE": str(repo / ".git" / "scratch-index")}

    def git(*args, data=None):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], env=env,
                              input=data, capture_output=True, check=True).stdout.strip()

    git("read-tree", base)
    lines = b""
    for path, entry in entries.items():
        name = path if isinstance(path, bytes) else path.encode()
        if entry is None:
            lines += b"0 " + b"0" * 40 + b"\t" + name + b"\0"
            continue
        mode, body = entry
        sha = git("rev-parse", base) if mode == SUBMODULE else git("hash-object", "-w", "--stdin", data=body.encode())
        lines += mode.encode() + b" " + sha + b"\t" + name + b"\0"
    git("update-index", "-z", "--index-info", data=lines)
    sha = git("commit-tree", git("write-tree").decode(), "-p", base, "-m", "work").decode()
    git("update-ref", ref, sha)
    return sha


def on_disk(repo):
    """Everything in the project folder but .git: {path: link target, file content, or None for a folder}. It walks by
    folder descriptor, so a path longer than the system takes is no problem."""
    out = {}
    root = os.fsencode(repo)
    for top, dirs, files, fd in os.fwalk(root):
        if top == root:
            dirs.remove(b".git")
        for name in dirs + files:
            mode = os.lstat(name, dir_fd=fd).st_mode
            if stat.S_ISLNK(mode):
                out[os.path.join(top, name)] = os.readlink(name, dir_fd=fd)
            elif stat.S_ISDIR(mode):
                out[os.path.join(top, name)] = None
            else:
                with open(os.open(name, os.O_RDONLY, dir_fd=fd), "rb") as f:
                    out[os.path.join(top, name)] = f.read()
    return out


class Case:
    """One task in review with passing tests, an approving review and an approved gate for the commit on its branch."""

    def __init__(self, conn, repo, *, main=None, branch=None, main_later=None, worktree_dir=".worktrees"):
        self.conn, self.repo = conn, repo
        commit(repo, "refs/heads/main", "HEAD", {".gitignore": (FILE, IGNORED), "base.txt": (FILE, "base\n"),
                                                 "d/tracked": (FILE, "t\n"), **(main or {})})
        fork = run_git(repo, "rev-parse", "main")
        self.head = commit(repo, "refs/heads/task/T-1", fork, branch)
        if main_later:
            commit(repo, "refs/heads/main", fork, main_later)
        run_git(repo, "reset", "-q", "--hard", "main")
        now = db.now()
        conn.execute("INSERT INTO project (id, uid, name, repo_path, worktree_dir, created_at) VALUES ('p',?,'p',?,?,?)",
                     (db.new_uid(), str(repo), worktree_dir, now))
        conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
                     " VALUES ('p','T-1',?,'ph','t','review','task/T-1','t',?)", (db.new_uid(), now))
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode,"
                     " status, decider_kind, created_at) VALUES ('p','A-1',?,'merge','m','T-1',?,'human','human',"
                     "'approved','human',?)", (db.new_uid(), json.dumps(  # its merge check ran on the main of now
                         {"head": self.head, "main_head": run_git(repo, "rev-parse", "main").strip()}), now))
        conn.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, commit_sha, outcome, ran_at)"
                     " VALUES ('p',?,'T-1','tests','fake-test',?,'pass',?)", (db.new_uid(), self.head, now))
        audit.record(conn, "p", "started review", "task", "T-1", {"run": "A-7.1", "commit": self.head}, actor_type="moshpit")
        conn.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                     " VALUES ('p',?,'T-1','A-7.1','approve','ok','[]',?)", (db.new_uid(), now))
        set_command(conn, "test", "fake-test", "p")

    def merge(self):
        project = dict(self.conn.execute("SELECT * FROM project WHERE id = 'p'").fetchone())
        return merge.merge_task(self.conn, Bus(), project, self.task(), actor_type="human", actor_id="po")

    def task(self):
        return dict(self.conn.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone())

    def refused(self, code, *shown):
        """The merge is refused, names the paths and changes nothing: no file, no commit, no task state."""
        files, main = on_disk(self.repo), run_git(self.repo, "rev-parse", "main")
        with pytest.raises(GateError) as e:
            self.merge()
        assert e.value.code == code, e.value.message
        for name in shown:
            assert name in e.value.message, e.value.message
        assert str(self.repo) not in e.value.message
        assert on_disk(self.repo) == files
        assert run_git(self.repo, "rev-parse", "main") == main
        assert run_git(self.repo, "status", "--porcelain", "--untracked-files=no") == ""
        assert self.task()["status"] == "review"
        return e.value.message


def put(repo, files):
    """The person's own files: {path: text, or a Path to link to}."""
    for name, body in files.items():
        p = os.path.join(os.fsencode(repo), name if isinstance(name, bytes) else name.encode())
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if isinstance(body, str):
            with open(p, "w") as f:
                f.write(body)
        else:
            os.symlink(body, p)


# moshpit's own paths: refused by name, also when nothing is there yet ---------------------------------------------

OWN = {
    "link over the worktree folder": (".worktrees", ".worktrees", (LINK, "elsewhere")),
    "file in the worktree folder": (".worktrees", ".worktrees/T-9/x", (FILE, "x")),
    "worktree folder in other letters": (".worktrees", ".WorkTrees", (LINK, "elsewhere")),
    "submodule as the worktree folder": (".worktrees", ".worktrees", (SUBMODULE, "")),
    "link over the configured folder": ("build/wt", "build/wt", (LINK, "elsewhere")),
    "file in the configured folder": ("build/wt", "build/wt/x", (FILE, "x")),
    "file as the parent of the configured folder": ("build/wt", "build", (FILE, "x")),
    "default folder when another is configured": ("build/wt", ".worktrees", (LINK, "elsewhere")),
    "configured folder in another Unicode form": ("caf\u00e9", "cafe\u0301", (LINK, "elsewhere")),
    "configured folder in a letter with two upper-case forms": ("\u0390", "\u0390".upper(), (LINK, "elsewhere")),
    "link as the definition folder": (".worktrees", ".moshpit", (LINK, "elsewhere")),
    "submodule as the definition folder": (".worktrees", ".moshpit", (SUBMODULE, "")),
    "definition folder in other letters": (".worktrees", ".Moshpit/gates.yaml", (FILE, "x")),
}


@pytest.mark.parametrize("there", [False, True], ids=["nothing there", "worktree there"])
@pytest.mark.parametrize("case", OWN)
def test_a_branch_that_changes_a_path_of_moshpit_is_refused(conn, repo, case, there):
    worktree_dir, path, entry = OWN[case]
    c = Case(conn, repo, worktree_dir=worktree_dir, branch={path: entry})
    if there:
        run_git(repo, "worktree", "add", "-q", "--detach", str(repo / worktree_dir / "T-2"), "main")
        put(repo, {f"{worktree_dir}/T-2/unsaved.txt": "not committed"})
    message = c.refused("MERGE_HYGIENE", *([path] if path.isascii() else []))
    assert "remove them from the branch" in message


def test_a_branch_that_deletes_a_file_in_the_worktree_folder_is_refused(conn, repo):
    Case(conn, repo, main={".worktrees/x": (FILE, "x")}, branch={".worktrees/x": None}).refused("MERGE_HYGIENE")


# files of the person -----------------------------------------------------------------------------------------------

IN_THE_WAY = {
    # name: (files of the person, what the branch writes, the path the refusal names)
    "ignored file": ({".env": "mine"}, {".env": (FILE, "b")}, ".env"),
    "same content": ({".env": "b"}, {".env": (FILE, "b")}, ".env"),
    "untracked file": ({"notes.txt": "mine"}, {"notes.txt": (FILE, "b")}, "notes.txt"),
    "file in an ignored folder": ({"cache/a/b": "mine"}, {"cache/a/b": (FILE, "b")}, "cache/a/b"),
    "ignored folder replaced by a file": ({"cache/a/b": "mine"}, {"cache": (FILE, "b")}, "cache/a/b"),
    "ignored folder replaced by a link": ({"cache/a/b": "mine"}, {"cache": (LINK, "d")}, "cache/a/b"),
    "ignored file replaced by a folder": ({"blocked": "mine"}, {"blocked/x": (FILE, "b")}, "blocked"),
    "ignored file replaced by a submodule": ({"blocked": "mine"}, {"blocked": (SUBMODULE, "")}, "blocked"),
    "tracked folder with an ignored file": ({"d/x.log": "mine"}, {"d/tracked": None, "d": (FILE, "b")}, "d/x.log"),
    "name that is not UTF-8": ({b"cache/\xff": "mine"}, {b"cache/\xff": (FILE, "b")}, "cache/"),
}


@pytest.mark.parametrize("case", IN_THE_WAY)
def test_a_merge_that_would_replace_a_file_of_the_person_is_refused(conn, repo, case):
    mine, branch, shown = IN_THE_WAY[case]
    c = Case(conn, repo, branch=branch)
    put(repo, mine)
    message = c.refused("MERGE_BLOCKED", shown)
    assert "retry the merge" in message


@pytest.mark.parametrize("target", ["file", "folder", "nothing"])
@pytest.mark.parametrize("path", ["link", "link/x"])
def test_an_ignored_link_of_the_person_is_not_replaced(conn, repo, tmp_path, path, target):
    c = Case(conn, repo, branch={path: (FILE, "b")})
    outside = tmp_path / "outside"
    if target == "file":
        outside.write_text("mine")
    elif target == "folder":
        outside.mkdir()
    put(repo, {"link": outside})
    c.refused("MERGE_BLOCKED", "link")
    assert target != "folder" or list(outside.iterdir()) == []


def test_a_link_to_an_empty_folder_counts_as_a_file_of_the_person(conn, repo, tmp_path):
    c = Case(conn, repo, branch={"cache": (FILE, "b")})
    (tmp_path / "empty").mkdir()
    put(repo, {"cache/link": tmp_path / "empty"})
    c.refused("MERGE_BLOCKED", "cache/link")


@pytest.mark.parametrize("branch", [{"s": (FILE, "b")}, {"s": None, "s/x": (FILE, "b")}], ids=["file", "folder"])
def test_files_in_a_submodule_folder_are_not_replaced(conn, repo, branch):
    c = Case(conn, repo, main={"s": (SUBMODULE, "")}, branch=branch)
    put(repo, {"s/mine": "mine"})
    c.refused("MERGE_BLOCKED", "s")


def test_a_submodule_that_git_is_told_to_ignore_is_still_seen(conn, repo):
    modules = '[submodule "blocked"]\n\tpath = blocked\n\turl = ./s\n\tignore = all\n'
    c = Case(conn, repo, main={".gitmodules": (FILE, modules)}, branch={"blocked": (SUBMODULE, "")})
    run_git(repo, "config", "diff.ignoreSubmodules", "all")
    put(repo, {"blocked": "mine"})
    c.refused("MERGE_BLOCKED", "blocked")


BODY = "".join(f"KEY{i}=v\n" for i in range(12))  # long enough for git to see a rename
CONFLICTS = {
    # name: (main, what the branch writes, what main gets later, files of the person, the files the refusal names)
    "ignored file, both renamed the tracked one": (
        {".env": (FILE, BODY)}, {".env": None, "sample": (FILE, BODY)}, {".env": None, "example": (FILE, BODY)},
        {".env": "mine"}, [".env", "example", "sample"]),
    "untracked file, both renamed the tracked one": (
        {"settings": (FILE, BODY)}, {"settings": None, "sample": (FILE, BODY)},
        {"settings": None, "example": (FILE, BODY)}, {"settings": "mine"}, ["example", "sample", "settings"]),
    "ignored file the branch adds": (
        {}, {"base.txt": (FILE, "b\n"), ".env": (FILE, "b")}, {"base.txt": (FILE, "m\n")}, {".env": "mine"}, ["base.txt"]),
    "file with the name git gives to one it moves aside": (
        {}, {"z/q": (FILE, "b")}, {"z": (FILE, "m")}, {"z~HEAD": "mine"}, ["z"]),
    "folder became a file in main": (
        {"b/x": (FILE, "1\n"), "b/y": (FILE, "1\n")}, {"b/y": (FILE, "2\n")},
        {"b/x": None, "b/y": None, "b": (FILE, "m")}, {}, ["b", "b/y"]),
    "deleted in main": ({}, {"base.txt": (FILE, "b\n")}, {"base.txt": None}, {"base.txt": "mine"}, ["base.txt"]),
    "moved aside in both the branch and main": (
        {}, {"p/q": (FILE, "b"), "z": (FILE, "b")}, {"p": (FILE, "m"), "z/q": (FILE, "m")}, {}, ["p", "z"]),
}


@pytest.mark.parametrize("case", CONFLICTS)
def test_a_merge_that_conflicts_changes_nothing_in_the_project_folder(conn, repo, case):
    main, branch, main_later, mine, named = CONFLICTS[case]
    c = Case(conn, repo, main=main, branch=branch, main_later=main_later)
    put(repo, mine)
    files, status = on_disk(repo), run_git(repo, "status", "--porcelain=v2", "--branch")
    with pytest.raises(merge.MergeConflict) as e:
        c.merge()
    assert sorted(e.value.files) == named  # names the person can find, not the ones git makes up
    assert on_disk(repo) == files
    assert run_git(repo, "status", "--porcelain=v2", "--branch") == status
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert c.task()["status"] == "stuck"
    detail = json.loads(conn.execute("SELECT detail FROM audit_event WHERE action = 'merge conflict'").fetchone()[0])
    assert detail["output"].startswith("CONFLICT") and detail["files"] == e.value.files


def test_a_conflicting_merge_of_a_path_of_moshpit_goes_to_the_builder(conn, repo):
    c = Case(conn, repo, branch={"base.txt": (FILE, "b\n"), ".worktrees": (LINK, "elsewhere")},
             main_later={"base.txt": (FILE, "m\n")})
    c.refused("MERGE_HYGIENE", ".worktrees")


def test_a_rename_onto_an_ignored_file_is_refused(conn, repo):
    c = Case(conn, repo, branch={"base.txt": None, ".env": (FILE, "base\n")})
    put(repo, {".env": "mine"})
    c.refused("MERGE_BLOCKED", ".env")


def test_a_path_that_cannot_be_looked_up_is_refused(conn, repo):
    Case(conn, repo, branch={"n" * 300: (FILE, "b")}).refused("MERGE_BLOCKED")


def test_a_folder_that_cannot_be_read_is_refused(conn, repo):
    """Folders in folders until the path is too long to open: this fails for every user, root too (chmod does not).
    They hold no file, so only the failed read can refuse the merge."""
    c = Case(conn, repo, branch={"cache": (FILE, "b")})
    (repo / "cache").mkdir()
    fd = os.open(repo / "cache", os.O_RDONLY)
    for _ in range(20):  # 20 names of 250 bytes: over the limit of 4096 bytes for a path
        os.mkdir("n" * 250, dir_fd=fd)
        below = os.open("n" * 250, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(fd)
    c.refused("MERGE_BLOCKED", "cache/nnn")


def test_a_merge_git_cannot_work_out_is_refused(conn, repo):
    c = Case(conn, repo, branch={"base.txt": (FILE, "b\n")}, main_later={"base.txt": (FILE, "m\n")})
    blob = run_git(repo, "rev-parse", "main:base.txt")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()  # main's version: only the merge reads it
    c.refused("MERGE_CHECK_ERROR")


# merges that keep working ------------------------------------------------------------------------------------------

FINE = {
    "add, change, delete, rename": ({}, {"new/a": (FILE, "a"), "base.txt": (FILE, "b\n"), "d/tracked": None,
                                         "d2/tracked": (FILE, "t\n")}, {}),
    "tracked folder becomes a file": ({}, {"d/tracked": None, "d": (FILE, "b")}, {}),
    "tracked file becomes a folder": ({}, {"base.txt": None, "base.txt/x": (FILE, "b")}, {}),
    "tracked link becomes a folder": ({"l": (LINK, "d")}, {"l": None, "l/tracked": (FILE, "b")}, {}),
    "submodule gets a new commit": ({"s": (SUBMODULE, "")}, {"s": (SUBMODULE, "")}, {"s/mine": "mine"}),
    "submodule goes away": ({"s": (SUBMODULE, "")}, {"s": None}, {"s/mine": "mine"}),
    "empty submodule becomes a folder": ({"s": (SUBMODULE, "")}, {"s": None, "s/x": (FILE, "b")}, {}),
    "new file next to ignored ones": ({}, {"cache/new": (FILE, "b")}, {"cache/mine": "mine", ".env": "mine"}),
    "delete next to an ignored file": ({}, {"d/tracked": None}, {"d/x.log": "mine"}),
}


@pytest.mark.parametrize("case", FINE)
def test_a_merge_with_nothing_in_the_way_goes_through(conn, repo, case):
    main, branch, mine = FINE[case]
    c = Case(conn, repo, main=main, branch=branch)
    put(repo, mine)
    assert c.merge()["task"]["status"] == "done"
    assert run_git(repo, "rev-parse", "main^2") == c.head
    assert run_git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    for name, body in mine.items():
        assert (repo / name).read_text() == body


def test_a_file_next_to_the_configured_worktree_folder_merges(conn, repo):
    c = Case(conn, repo, worktree_dir="build/wt", branch={"build/other": (FILE, "b")})
    assert c.merge()["task"]["status"] == "done"


# the flow (moshpit.flow.service, over HTTP): who is told ------------------------------------------------------------

def test_the_merge_request_sends_a_path_of_moshpit_back_before_anyone_approves(manual):
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    (f.repo / ".worktrees" / ids[0] / ".worktrees").symlink_to("elsewhere")
    run_git(f.repo / ".worktrees" / ids[0], "add", "-f", ".worktrees")
    run_git(f.repo / ".worktrees" / ids[0], "commit", "-q", "-m", "more")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    r = f.post(f"/tasks/{ids[0]}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_HYGIENE", r.text
    assert ".worktrees" in r.json()["error"]["message"]
    assert f.approvals("merge") == []


@pytest.mark.parametrize("review", ["starting", "running"])
def test_an_approved_merge_of_a_path_of_moshpit_goes_back_to_the_builder(build_flow, monkeypatch, review):
    f, up, read = build_flow, threading.Event(), threading.Event()
    adapter = f.c.app.state.flow.get_mgr().adapter
    start = adapter.start

    async def start_when_up(spec):
        if live():
            await hold_open(up)
        return await start(spec)

    live = lambda: f.sql("SELECT id FROM run WHERE agent_id = 'A-07' AND status = 'running'")  # noqa: E731

    async def reviewer(client, text, tools):
        await hold_open(read)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    monkeypatch.setattr(adapter, "start", start_when_up)
    if review == "running":
        up.set()
    tid = build_one(f)[0]
    wt = f.repo / ".worktrees" / tid
    (wt / ".worktrees").symlink_to("elsewhere")
    run_git(wt, "add", "-f", ".worktrees")
    run_git(wt, "commit", "-q", "-m", "more")
    told = []

    async def again(client, text, tools):
        told.append(text)

    f.script.on["backend-dev"] = again
    f.until(live, "the review has a run")
    f.c.app.state.flow.auto_review = False  # a person decides without a review: this one has not reported yet
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    a = open_gate(f.c.app, gate="merge", title="merge", task_id=tid, role=f.task(tid)["role_id"], payload={
        "branch": f.task(tid)["branch"], "head": run_git(wt, "rev-parse", "HEAD"), "outside_owns": [".worktrees"],
        "main_head": run_git(f.repo, "rev-parse", "main")})
    m = f.ok(f.decide(a["id"]))["effects"]["merge"]
    assert m["outcome"] == "failed" and m["code"] == "MERGE_HYGIENE", m
    f.until(lambda: f.sql("SELECT 1 FROM start_queue WHERE task_id = ?", tid), "the builder waits for the review to end")
    up.set()
    read.set()
    f.until(lambda: told, "the builder is told")
    assert ".worktrees" in told[0] and "remove them from the branch" in told[0]
    assert wt.is_dir() and not (f.repo / ".worktrees").is_symlink()


def test_the_person_moves_the_file_and_the_same_approval_merges(build_flow):
    f = build_flow
    tid = approved_one(f)
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    (f.repo / "add.py").write_text("mine")
    m = f.ok(f.decide(a["id"]))["effects"]["merge"]
    assert m["outcome"] == "failed" and m["code"] == "MERGE_BLOCKED" and "add.py" in m["message"], m
    assert (f.repo / "add.py").read_text() == "mine" and f.task(tid)["status"] == "review"
    r = f.post(f"/tasks/{tid}/merge")  # a retry while the file is still there
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_BLOCKED", r.text
    (f.repo / "add.py").rename(f.repo.parent / "kept.py")
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done" and (f.repo / "add.py").read_text() == GOOD_ADD
