"""GitHub's main comes back into the project's main. The server is a local bare repo behind a fake ssh; the mirror, the
project repo and the database are real. Keys and tokens are FAKE."""

import os
import subprocess
import threading

import pytest

from moshpit import db, gitsafe, mirror_remote
from moshpit.flow import github_main
from moshpit.flow.gitio import REPO_LOCK
from tests.conftest import run_git
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_open_pr import configure
from tests.test_post_guard import HOLDS
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)
from tests.waiting import until


@pytest.fixture
def g(w):  # noqa: F811
    """`work` is the project's own checkout, on main. `there` is a person's clone of the server."""
    configure(w.data, "p", w.key)
    w.project |= {"repo_path": str(w.work), "worktree_dir": ".worktrees"}
    w.sql("UPDATE project SET autonomy = 'autonomous', repo_path = ?", str(w.work))
    w.there = w.dir / "there"
    run_git(w.dir, "clone", "-q", str(w.server), str(w.there))

    def on_github(files, msg="on GitHub", *, force=False):
        for name, text in files.items():
            (w.there / name).parent.mkdir(parents=True, exist_ok=True)
            (w.there / name).write_text(text)
        run_git(w.there, "add", "-A", "-f")
        run_git(w.there, "commit", "-q", "--allow-empty", "-m", msg)
        run_git(w.there, "push", "-q", *(["-f"] if force else []), "origin", "HEAD:refs/heads/main")
        return run_git(w.there, "rev-parse", "HEAD")
    w.on_github = on_github
    w.main = lambda: run_git(w.work, "rev-parse", "refs/heads/main")
    w.take = lambda conn=None, **k: github_main.take(conn or w.conn, w.project, **k)
    w.sql_all = lambda text: [dict(r) for r in w.conn.execute(text)]
    w.note = lambda: github_main.note(w.conn, "p")
    w.state = lambda: (w.main(), run_git(w.work, "status", "--porcelain", "--ignored"), run_git(w.work, "symbolic-ref", "HEAD"),
                       {f.name: f.read_bytes() for f in w.work.iterdir() if f.is_file()})
    return w


def parents(w, sha):  # noqa: F811
    return run_git(w.work, "rev-list", "--parents", "-n", "1", sha).split()[1:]


# ---------------------------------------------------------------- the two mains are joined


def test_a_main_that_is_behind_moves_forward_to_the_commit_on_github(g):
    sha = g.on_github({"a.txt": "a\n"})
    out = g.take()
    assert (out["outcome"], out["commit"], g.main()) == ("taken", sha, sha)
    assert (g.work / "a.txt").read_text() == "a\n" and run_git(g.work, "status", "--porcelain") == "" and g.note() == ""


def test_two_mains_with_own_commits_are_joined_by_one_merge_commit(g):
    plan, there = g.commit({"plan.md": "plan\n"}), g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken"
    assert parents(g, g.main()) == [plan, there]  # nothing is dropped, and the project's main is the first parent
    assert (g.work / "plan.md").exists() and (g.work / "a.txt").exists()
    assert run_git(g.work, "log", "-1", "--format=%an <%ae>") == "moshpit <moshpit@localhost>"


@pytest.mark.parametrize("ahead", [False, True])
def test_with_nothing_new_on_github_nothing_is_committed(g, ahead):
    if ahead:
        g.commit({"plan.md": "plan\n"})
    before = g.state()
    assert g.take()["outcome"] == "same" and g.state() == before


def test_a_second_run_adds_nothing(g):
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    g.take()
    before = g.state()
    assert g.take()["outcome"] == "same" and g.state() == before


def test_nothing_of_the_step_stays_in_the_project_repo(g):
    """No remote, no new branch, no ref of moshpit, no FETCH_HEAD; a tag of the server is not taken."""
    refs, config = run_git(g.work, "for-each-ref", "--format=%(refname)"), (g.work / ".git" / "config").read_bytes()
    run_git(g.there, "tag", "v9")
    g.on_github({"a.txt": "a\n"})
    run_git(g.there, "push", "-q", "origin", "v9")
    g.take()
    assert run_git(g.work, "for-each-ref", "--format=%(refname)") == refs
    assert (g.work / ".git" / "config").read_bytes() == config and not (g.work / ".git" / "FETCH_HEAD").exists()


def test_a_hook_or_a_program_in_the_projects_config_does_not_run(g):
    ran = g.dir / "ran"
    for name in ("post-merge", "reference-transaction", "pre-merge-commit", "commit-msg"):
        hook = g.work / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho {name} >> '{ran}'\n")
        hook.chmod(0o755)
    run_git(g.work, "config", "core.fsmonitor", f"touch '{ran}'")
    g.commit({"plan.md": "plan\n"})
    ran.unlink(missing_ok=True)  # the commit above is the test's own
    g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and not ran.exists()


# ---------------------------------------------------------------- what stops it: the project stays as it was


def conflict(g):
    g.commit({"README.md": "here\n"})
    g.on_github({"README.md": "there\n"})


def dirty(g):
    g.on_github({"a.txt": "a\n"})
    (g.work / "README.md").write_text("a person's work\n")


def other_branch(g):
    g.on_github({"a.txt": "a\n"})
    run_git(g.work, "checkout", "-q", "-b", "mine")


def in_the_way(g):
    g.on_github({"a.txt": "a\n"})
    (g.work / "a.txt").write_text("a person's file\n")


def in_the_way_and_ignored(g):
    g.commit({".gitignore": "a.txt\n"})
    in_the_way(g)


def path_of_moshpit(g):
    g.on_github({".worktrees/x": "x\n"})


def rewritten(g):
    g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken"
    run_git(g.there, "reset", "-q", "--hard", g.first)
    g.on_github({"b.txt": "b\n"}, force=True)


def setup_file(path):
    def change(g):
        g.on_github({path: "x\n"})
    return change


STOPS = {
    "conflict": (conflict, "CONFLICT", "README.md"),
    "uncommitted work": (dirty, "REPO_DIRTY", "uncommitted"),
    "another branch is checked out": (other_branch, "WRONG_BRANCH", "check out main"),
    "an untracked file": (in_the_way, "MERGE_BLOCKED", "a.txt"),
    "an ignored file": (in_the_way_and_ignored, "MERGE_BLOCKED", "a.txt"),
    "a path of moshpit": (path_of_moshpit, "MERGE_HYGIENE", ".worktrees"),
    "main was rewritten there": (rewritten, "REWRITTEN", "no longer has"),
    **{f"changes {path}": (setup_file(path), "NEEDS_PERSON", path) for path in
       (".moshpit/roles.yaml", ".moshpit/project.yaml", ".mise.toml", ".claude/settings.json", ".mcp.json")},
}


@pytest.mark.parametrize(("make", "code", "says"), STOPS.values(), ids=STOPS)
def test_what_a_person_must_decide_changes_nothing_and_is_on_the_page(g, make, code, says):
    make(g)
    before = g.state()
    out = g.take()
    assert (out["outcome"], out["code"]) == ("refused", code) and g.state() == before
    assert says in g.note() and str(g.work) not in g.note()
    assert not (g.work / ".git" / "MERGE_HEAD").exists()


def test_a_rewritten_main_that_a_person_merged_is_settled(g):
    rewritten(g)
    assert g.take()["code"] == "REWRITTEN"
    run_git(g.work, "pull", "-q", "--no-rebase", "--no-edit", str(g.server), "main")  # the person does what the page says
    assert g.take()["outcome"] == "same" and g.note() == ""
    sha = g.on_github({"c.txt": "c\n"})  # and from here it goes on by itself
    assert g.take()["outcome"] == "taken" and sha in run_git(g.work, "rev-list", "main").split()


def test_a_merge_that_git_refuses_leaves_main_and_is_on_the_page(g):
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    before = g.state()
    lock = g.work / ".git" / "index.lock"  # another git works in the checkout
    lock.touch()
    out = g.take()
    lock.unlink()
    assert (out["outcome"], out["code"]) == ("refused", "MERGE_FAILED") and g.state() == before and "git status" in g.note()
    assert g.take()["outcome"] == "taken"


def test_the_note_goes_away_once_the_step_works(g):
    dirty(g)
    g.take()
    assert g.note()
    run_git(g.work, "checkout", "-q", "README.md")
    assert g.take()["outcome"] == "taken" and g.note() == ""


@pytest.mark.parametrize("broken", ["the network", "the host key", "the key file"])
def test_a_server_that_cannot_be_read_changes_nothing(g, broken):
    g.on_github({"a.txt": "a\n"})
    if broken == "the network":
        g.server.rename(g.dir / "gone")
    elif broken == "the host key":
        (g.data / "known_hosts" / "p").unlink()
    else:
        os.chmod(g.key, 0o644)
    before = g.state()
    assert g.take()["outcome"] == "failed" and g.state() == before
    assert g.note() and str(g.dir) not in g.note() and str(g.data) not in g.note()


def test_a_copy_that_fails_changes_nothing(g, monkeypatch):
    g.on_github({"a.txt": "a\n"})
    monkeypatch.setattr(gitsafe, "fetch_to_project", lambda *a, **k: subprocess.CompletedProcess([], 128, "", "FAKE words"))
    before, out = g.state(), g.take()
    assert (out["outcome"], out["code"]) == ("failed", "GIT_FAILED") and g.state() == before and "FAKE" not in g.note()


def test_push_settings_that_go_away_during_the_look_end_it(g, monkeypatch):
    g.on_github({"a.txt": "a\n"})
    monkeypatch.setattr(github_main, "settings", lambda *a: None)
    assert g.take()["code"] == "SETTINGS_CHANGED" and g.calls() == [] and g.main() == g.first


def test_the_copy_goes_only_into_a_main_checkout(g):
    plain = g.dir / "plain"
    plain.mkdir()
    with pytest.raises(gitsafe.AgentRepoRefused):
        gitsafe.fetch_to_project(g.mirror, plain, g.first, g.first)


@pytest.mark.parametrize("good", [True, False])
def test_the_copy_checks_every_object(g, good):
    """The mirror checks what it gets; the way into the project checks it again. A tree may not have an entry `.git`."""
    blob = run_git(g.mirror, "rev-parse", f"{g.first}:README.md")
    tree = g.dir / "tree"
    tree.write_bytes(b"100644 " + (b"a.txt" if good else b".git") + b"\0" + bytes.fromhex(blob))
    made = run_git(g.mirror, "hash-object", "-w", "--literally", "-t", "tree", str(tree))
    sha = run_git(g.mirror, "commit-tree", made, "-p", g.first, "-m", "x")
    assert (gitsafe.fetch_to_project(g.mirror, g.work, sha, g.first).returncode == 0) is good


@pytest.mark.parametrize("sha", ["main", "--upload-pack=x", "a" * 39, "refs/heads/main"])
def test_the_copy_takes_only_a_full_commit_id(g, sha):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.fetch_to_project(g.mirror, g.work, sha, g.first)


# ---------------------------------------------------------------- when it is off, held or not alone


@pytest.mark.parametrize("off", [
    lambda g: g.sql("UPDATE project SET autonomy = 'supervised'"),
    lambda g: configure(g.data, "p", g.key, forge=None),
    lambda g: configure(g.data, "p", g.key, task_branches=False),
], ids=["not autonomous", "no forge section", "the push is off"])
def test_a_project_without_the_setup_is_left_alone(g, off):
    g.on_github({"a.txt": "a\n"})
    off(g)
    assert g.take() is None and g.calls() == [] and g.main() == g.first and g.note() == ""


@pytest.mark.parametrize("name", ["kill", "paused"])
def test_a_stopped_project_makes_no_call_and_moves_no_main(g, name):
    hold, lift = HOLDS[name]
    g.on_github({"a.txt": "a\n"})
    hold(g.conn)
    g.conn.commit()
    assert g.take()["outcome"] == "held" and g.calls() == [] and g.main() == g.first
    lift(g.conn)
    g.conn.commit()
    assert g.take()["outcome"] == "taken"


@pytest.mark.parametrize("name", ["kill", "paused"])
def test_a_stop_during_the_fetch_keeps_main_where_it_is(g, monkeypatch, name):
    g.on_github({"a.txt": "a\n"})
    fetch = mirror_remote.fetch_main

    def slow(*a, **k):
        sha = fetch(*a, **k)
        HOLDS[name][0](g.conn)
        g.conn.commit()
        return sha
    monkeypatch.setattr(mirror_remote, "fetch_main", slow)
    assert g.take()["outcome"] == "held" and g.main() == g.first


def test_no_lock_is_held_during_the_network_call(g, monkeypatch):
    g.on_github({"a.txt": "a\n"})
    fetch, seen = mirror_remote.fetch_main, []

    def look(*a, **k):
        def other():
            got = REPO_LOCK.acquire(blocking=False)
            if got:
                REPO_LOCK.release()
            seen.append(got)
        t = threading.Thread(target=other)
        t.start()
        t.join(10)
        seen.append(not g.conn.in_transaction)
        return fetch(*a, **k)
    monkeypatch.setattr(mirror_remote, "fetch_main", look)
    assert g.take()["outcome"] == "taken" and seen == [True, True]


def test_a_commit_made_while_the_step_waits_for_the_repo_is_kept(g):
    there, out = g.on_github({"a.txt": "a\n"}), {}
    path = g.conn.execute("PRAGMA database_list").fetchone()[2]

    def work():
        conn = db.connect(path)
        try:
            out.update(g.take(conn))
        finally:
            conn.close()
    t = threading.Thread(target=work, daemon=True)
    with REPO_LOCK:  # a local merge has the repo
        t.start()
        until(lambda: len(g.calls()) == 1, "the step asked the server")
        mine = g.commit({"plan.md": "plan\n"})
    t.join(60)
    assert not t.is_alive() and out["outcome"] == "taken" and parents(g, g.main()) == [mine, there]


def test_a_crash_after_the_copy_leaves_a_state_the_next_run_finishes(g, monkeypatch):
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    copy = gitsafe.fetch_to_project

    def crash(*a, **k):
        copy(*a, **k)
        raise KeyboardInterrupt
    monkeypatch.setattr(gitsafe, "fetch_to_project", crash)
    before = g.state()
    with pytest.raises(KeyboardInterrupt):
        g.take()
    assert g.state() == before and not g.conn.in_transaction
    monkeypatch.setattr(gitsafe, "fetch_to_project", copy)
    assert g.take()["outcome"] == "taken" and len(parents(g, g.main())) == 2


# ---------------------------------------------------------------- in the app


@pytest.fixture
def a(forge):  # noqa: F811
    """The app with a project on GitHub. `on_github` is a commit of a person there."""
    configure(forge.data, "demo", forge.key)
    forge.flow = forge.f.c.app.state.flow
    with forge.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = 'autonomous'")
        c.commit()
    forge.flow.pr_runner = FakeGh()
    there = forge.dir / "there"
    run_git(forge.dir, "clone", "-q", str(forge.server), str(there))

    def on_github(name, text):
        (there / name).write_text(text)
        run_git(there, "add", "-A")
        run_git(there, "commit", "-q", "-m", "on GitHub")
        run_git(there, "push", "-q", "origin", "HEAD:refs/heads/main")
        return run_git(there, "rev-parse", "HEAD")
    forge.on_github = on_github
    forge.has = lambda sha: sha in run_git(forge.f.repo, "rev-list", "refs/heads/main").split()
    forge.steps = lambda: forge.f.sql("SELECT args FROM held_step WHERE step = 'github_main_held'")
    forge.page = lambda: [n["text"] for n in forge.f.get("/next").json()["not_pushed"]]
    forge.look = lambda: forge.f.c.portal.call(forge.flow.start_queue_at_boot)
    forge.idle = lambda: forge.f.until(lambda: not forge.flow.background, "the steps are over")
    return forge


@needs_sandbox
def test_the_push_of_a_task_brings_main_back(a):
    sha = a.on_github("a.txt", "a\n")
    build_one(a.f)
    a.f.until(lambda: a.has(sha), "the commit is in the project's main")
    a.idle()
    assert a.page() == []


def test_the_start_of_the_server_brings_main_back(a):
    sha = a.on_github("a.txt", "a\n")
    a.look()
    a.f.until(lambda: a.has(sha), "the commit is in the project's main")


def test_the_page_shows_the_reason_and_an_open_page_hears_of_it(a, monkeypatch):
    seen, publish = [], a.flow.bus.publish
    monkeypatch.setattr(a.flow.bus, "publish", lambda e: (seen.append((e["kind"], e.get("code"))), publish(e)))
    a.on_github(".mcp.json", "{}\n")
    a.look()
    a.f.until(a.page, "the reason")
    a.idle()
    assert ".mcp.json" in a.page()[0] and ("push", "NEEDS_PERSON") in seen


@pytest.mark.parametrize("name", ["kill", "paused"])
def test_a_stop_keeps_the_step_and_it_runs_when_the_stop_ends(a, name):
    hold, lift = HOLDS[name]
    sha = a.on_github("a.txt", "a\n")
    with a.flow.conn() as c:
        hold(c, "demo")
        c.commit()
    a.look()
    a.f.until(a.steps, "the step waits")
    a.idle()
    a.f.c.portal.call(a.flow._replay_held)  # still stopped: it stays
    a.idle()
    assert len(a.steps()) == 1 and not a.has(sha) and not (a.dir / "calls").exists()
    with a.flow.conn() as c:
        lift(c, "demo")
        c.commit()
    a.f.c.portal.call(a.flow._replay_held)
    a.f.until(lambda: a.has(sha), "the commit is in the project's main")
    a.idle()
    assert a.steps() == []


def test_a_project_that_is_not_on_github_is_passed_over(forge):  # noqa: F811
    f = forge.f
    f.c.portal.call(f.c.app.state.flow._take_github_main, "demo")
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'github main'") == [] and not (forge.dir / "calls").exists()
