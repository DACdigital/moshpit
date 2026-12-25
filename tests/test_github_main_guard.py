"""The way back from GitHub has the guard of a local merge: the locks, the checks around the merge, what only a person may
take, and what it leaves alone. Real repos as in test_github_main.py. Keys and tokens are FAKE."""

import asyncio
import os
import sqlite3
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror_remote, push_scan, sandbox
from moshpit.flow import github_main, merge, merge_guard
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_github_main import a, g  # noqa: F401  (fixtures)
from tests.test_merge_result import gate  # noqa: F401  (fixture)
from tests.test_post_guard import HOLDS
from tests.test_push_caller import forge  # noqa: F401  (fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)

TOKEN = "ghp_" + "a1" * 15


def after(monkeypatch, module, name, then):
    """`then()` runs when the real `module.name` has returned."""
    real = getattr(module, name)

    def wrapped(*args, **kw):
        out = real(*args, **kw)
        then()
        return out
    monkeypatch.setattr(module, name, wrapped)


def before(monkeypatch, module, name, first):
    real = getattr(module, name)

    def wrapped(*args, **kw):
        first()
        return real(*args, **kw)
    monkeypatch.setattr(module, name, wrapped)


# ---------------------------------------------------------------- the locks


def test_the_merge_holds_the_lock_of_the_repo_and_of_the_database(g, monkeypatch):  # noqa: F811
    path, free = g.conn.execute("PRAGMA database_list").fetchone()[2], {}

    def other():
        free["repo"] = REPO_LOCK.acquire(blocking=False)
        if free["repo"]:
            REPO_LOCK.release()
        conn = sqlite3.connect(path, timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            free["database"] = True
        except sqlite3.OperationalError:
            free["database"] = False
        finally:
            conn.close()

    def look():
        t = threading.Thread(target=other)
        t.start()
        t.join(30)
    before(monkeypatch, merge, "merge_checked", look)
    g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and free == {"repo": False, "database": False}


def test_a_look_and_a_push_of_one_project_take_turns(a, monkeypatch):  # noqa: F811
    seen = []
    before(monkeypatch, github_main, "take", lambda: seen.append(a.flow._push_locks["demo"].locked()))
    a.look()
    a.idle()
    assert seen == [True]


# ---------------------------------------------------------------- the server stops


def test_a_stop_of_the_server_ends_the_look(g, monkeypatch):  # noqa: F811
    stopping, seen = threading.Event(), []

    def stop():
        seen.append(sandbox.stop_event() is stopping)  # what kills a git call that hangs
        stopping.set()
    after(monkeypatch, mirror_remote, "fetch_main", stop)
    g.on_github({"a.txt": "a\n"})
    assert g.take(stopping=stopping)["outcome"] == "held" and seen == [True] and g.main() == g.first


def test_a_stop_after_the_copy_starts_no_merge_and_is_no_finding(g, monkeypatch):  # noqa: F811
    stopping = threading.Event()
    after(monkeypatch, gitsafe, "fetch_to_project", stopping.set)
    g.on_github({"a.txt": "a\n"})
    assert g.take(stopping=stopping)["outcome"] == "held" and g.main() == g.first
    assert github_main.on_page(g.conn, g.project) == []


def test_the_server_waits_for_the_look_and_stores_it(a, monkeypatch):  # noqa: F811
    started, waited_for, wait = threading.Event(), threading.Event(), asyncio.wait

    async def waits(steps, **kw):
        if any(t.get_coro().__name__ == "_take_github_main" for t in steps):
            waited_for.set()
        return await wait(steps, **kw)

    def hang():
        started.set()
        sandbox.stop_event().wait(60)
        waited_for.wait(5)  # the killed call ends only when the server waits for it
    before(monkeypatch, mirror_remote, "fetch_main", hang)
    a.on_github("a.txt", "a\n")
    a.look()
    a.f.until(started.is_set, "the look asks the server")
    monkeypatch.setattr(asyncio, "wait", waits)
    a.f.c.portal.call(a.flow.stop_pushes)
    assert len(a.steps()) == 1


# ---------------------------------------------------------------- around the merge


def test_a_commondir_file_that_comes_after_the_checks_stops_the_merge(g, monkeypatch):  # noqa: F811
    """git would read the branches of another repo through it, so the merge would only look done."""
    other = g.dir / "other"
    run_git(g.dir, "clone", "-q", str(g.server), str(other))
    file = g.work / ".git" / "commondir"
    after(monkeypatch, merge_guard, "in_the_way", lambda: file.write_text(f"{other}/.git\n"))
    g.on_github({"a.txt": "a\n"})
    out = g.take()
    file.unlink()
    assert (out["outcome"], out["code"]) == ("refused", "GIT_COMMONDIR") and g.main() == g.first and "commondir" in g.note()


def test_a_merge_that_stops_half_way_is_undone(g, monkeypatch):  # noqa: F811
    g.commit({"README.md": "here\n"})
    g.on_github({"README.md": "there\n"})
    preview, was = merge_guard.preview, g.state()
    monkeypatch.setattr(merge_guard, "preview", lambda *args: replace(preview(*args), conflict=False))  # it missed one
    out = g.take()
    assert (out["outcome"], out["code"]) == ("refused", "MERGE_FAILED") and g.state() == was
    assert not (g.work / ".git" / "MERGE_HEAD").exists()


UNFINISHED = ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"]


@pytest.mark.parametrize("name", UNFINISHED)
def test_a_persons_unfinished_merge_is_left_as_it_is(g, name):  # noqa: F811
    g.on_github({"a.txt": "a\n"})
    file = g.work / ".git" / name
    file.write_text(f"{g.first}\n")
    out = g.take()
    assert (out["outcome"], out["code"]) == ("refused", "REPO_DIRTY") and "not finished" in g.note()
    assert g.main() == g.first and file.read_text() == f"{g.first}\n"
    with pytest.raises(GateError) as e:  # the local merge has the same check
        merge.require_checkout(str(g.work), "main")
    assert e.value.code == "REPO_DIRTY"


def test_a_merge_that_a_person_starts_at_that_moment_is_not_undone(g, monkeypatch):  # noqa: F811
    file = g.work / ".git" / "MERGE_HEAD"
    after(monkeypatch, merge_guard, "in_the_way", lambda: file.write_text(f"{g.first}\n"))
    g.on_github({"a.txt": "a\n"})
    assert g.take()["code"] == "MERGE_FAILED" and file.read_text() == f"{g.first}\n" and g.main() == g.first


def test_a_merge_option_in_the_projects_config_does_not_drop_what_github_has(g):  # noqa: F811
    run_git(g.work, "config", "branch.main.mergeOptions", "-s ours")
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and (g.work / "a.txt").read_text() == "a\n"


def test_a_merge_with_another_result_than_the_checked_one_is_an_error(g):  # noqa: F811
    """For both merges: what the guard looked at is what must be in main."""
    run_git(g.work, "checkout", "-q", "-b", "side")
    sha = g.commit({"a.txt": "a\n"})
    run_git(g.work, "checkout", "-q", "main")
    seen = merge_guard.preview(g.work, g.first, sha)
    other = run_git(g.work, "rev-parse", f"{g.first}^{{tree}}")
    with pytest.raises(GateError) as e:
        merge.merge_checked(str(g.work), "main", sha, replace(seen, tree=other), "--no-ff", "-m", "x")
    assert e.value.code == "MERGE_DIFFERS" and "git show" in e.value.message


def test_a_file_name_that_is_no_text_does_not_break_the_step(g):  # noqa: F811
    run_git(g.work, "config", "core.quotePath", "false")
    with open(os.path.join(os.fsencode(g.there), b"\xff.txt"), "wb") as f:
        f.write(b"x\n")
    sha = g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and g.main() == sha


def test_autonomous_mode_switched_off_during_the_fetch_moves_nothing(g, monkeypatch):  # noqa: F811
    after(monkeypatch, mirror_remote, "fetch_main", lambda: g.sql("UPDATE project SET autonomy = 'supervised'"))
    g.on_github({"a.txt": "a\n"})
    assert g.take() is None and g.main() == g.first


def test_with_autonomous_mode_off_the_page_says_nothing_and_a_stop_stores_no_look(g):  # noqa: F811
    g.commit({"README.md": "here\n"})
    g.on_github({"README.md": "there\n", "settings.txt": f"{TOKEN}\n"})
    assert g.take()["code"] == "CONFLICT" and len(github_main.on_page(g.conn, g.project)) == 2
    g.sql("UPDATE project SET autonomy = 'supervised'")
    assert github_main.on_page(g.conn, g.project) == []
    HOLDS["kill"][0](g.conn)
    g.conn.commit()
    assert g.take() is None


# ---------------------------------------------------------------- the copy


def evil_tree(g):
    blob = run_git(g.mirror, "rev-parse", f"{g.first}:README.md")
    file = g.dir / "tree"
    file.write_bytes(b"100644 .git\0" + bytes.fromhex(blob))
    made = run_git(g.mirror, "hash-object", "-w", "--literally", "-t", "tree", str(file))
    return run_git(g.mirror, "commit-tree", made, "-p", g.first, "-m", "x")


@pytest.mark.parametrize("key", ["core.alternateRefsCommand", "fetch.fsck.hasDotgit"])
def test_the_projects_config_has_no_say_in_the_copy(g, key):  # noqa: F811
    ran = g.dir / "ran"
    other = g.dir / "other"
    run_git(g.dir, "clone", "-q", str(g.server), str(other))
    (g.work / ".git" / "objects" / "info").mkdir(exist_ok=True)
    (g.work / ".git" / "objects" / "info" / "alternates").write_text(f"{other}/.git/objects\n")
    run_git(g.work, "config", key, f"touch '{ran}'; :" if "Command" in key else "ignore")
    g.on_github({"a.txt": "a\n"})
    good = mirror_remote.fetch_main(g.data, "p", "main", remote=github_main.settings(g.conn, "p").remote, key=str(g.key))
    assert gitsafe.fetch_to_project(g.mirror, g.work, good, g.first).returncode == 0 and not ran.exists()
    assert gitsafe.fetch_to_project(g.mirror, g.work, evil_tree(g), g.first).returncode != 0


def test_the_copy_brings_only_what_is_new(g, monkeypatch):  # noqa: F811
    g.on_github({"a.txt": "a\n"})
    copy, count = gitsafe.fetch_to_project, []

    def counted(*args, **kw):
        for call in (lambda: None, lambda: copy(*args, **kw)):
            out = call()
            count.append(len(run_git(g.work, "cat-file", "--batch-all-objects", "--batch-check").splitlines()))
        return out
    monkeypatch.setattr(gitsafe, "fetch_to_project", counted)
    assert g.take()["outcome"] == "taken" and count[1] == count[0] + 3


def test_the_copy_needs_a_sound_mirror_and_a_known_git(g, monkeypatch):  # noqa: F811
    (g.mirror / "objects" / "info").mkdir(exist_ok=True)
    file = g.mirror / "objects" / "info" / "alternates"
    file.write_text("/fake\n")
    with pytest.raises(gitsafe.MirrorRefused):
        gitsafe.fetch_to_project(g.mirror, g.work, g.first, g.first)
    file.unlink()

    def old():
        raise gitsafe.GitTooOld("FAKE")
    monkeypatch.setattr(gitsafe, "require_git", old)
    with pytest.raises(gitsafe.GitTooOld):
        gitsafe.fetch_to_project(g.mirror, g.work, g.first, g.first)


# ---------------------------------------------------------------- a rewritten main, and the note


def test_a_main_that_goes_back_and_then_another_way_is_rewritten(g):  # noqa: F811
    newest = g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken"
    run_git(g.there, "reset", "-q", "--hard", g.first)
    run_git(g.there, "push", "-q", "-f", "origin", "HEAD:refs/heads/main")
    out = g.take()
    assert (out["outcome"], out["commit"]) == ("same", newest)  # the newest commit it has seen stays the mark
    g.on_github({"b.txt": "b\n"}, force=True)
    assert g.take()["code"] == "REWRITTEN" and g.main() == newest


@pytest.mark.parametrize("folder", [".worktrees", ".moshpit"])
def test_names_from_outside_are_cleaned_and_few(g, folder):  # noqa: F811
    g.on_github({f"{folder}/<b>\n{n}{'x' * 100}": "x\n" for n in range(300)})
    assert g.take()["outcome"] == "refused"
    assert len(g.note()) < 2500 and "\n" not in g.note() and "<b>" not in g.note() and "more" in g.note()


def test_a_path_in_an_error_is_not_on_the_page(g, monkeypatch):  # noqa: F811
    def broken(*args):
        raise GateError(409, "MERGE_CHECK_ERROR", f"git cannot read {g.work}/x and {Path.home()}/y")
    monkeypatch.setattr(merge_guard, "preview", broken)
    g.on_github({"a.txt": "a\n"})
    assert g.take()["code"] == "MERGE_CHECK_ERROR" and "git cannot read" in g.note() and str(g.work) not in g.note()
    assert str(Path.home()) not in g.note()


# ---------------------------------------------------------------- dependency files: as in a local merge, once per content

DEPS = ["package.json", "requirements.txt", "sub/pyproject.toml"]


@pytest.mark.parametrize("path", DEPS)
def test_a_dependency_file_waits_for_a_person(g, path):  # noqa: F811
    g.on_github({path: "x\n"})
    was = g.state()
    assert g.take()["code"] == "NEEDS_PERSON" and g.state() == was and path in g.note() and "dependencies" in g.note()


def test_a_dependency_file_that_the_project_already_has_asks_nothing(g):  # noqa: F811
    """moshpit merged the task here, a person merged its pull request there: main gets nothing new in that file."""
    g.commit({"package.json": "{}\n"})
    sha = g.on_github({"package.json": "{}\n", "a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and sha in run_git(g.work, "rev-list", "main").split()


def approved(g, files, *, by="human", shown=None, status="approved"):
    """A decided merge gate of a task branch with `files`. The branch is not merged here."""
    run_git(g.work, "checkout", "-q", "-b", "task/T-1")
    gate_of(g, g.commit(files), by=by, status=status, dependency_files=list(files) if shown is None else shown)


def gate_of(g, head, *, by="human", status="approved", **shown):
    """The decided merge gate of the task branch, which is checked out. Main is checked out after it."""
    run_git(g.work, "checkout", "-q", "main")
    raised = approvals.raise_gate(g.conn, None, "p", "merge", "Merge", task_id="T-1",
                                  payload={"branch": "task/T-1", "head": head, **shown}).approval
    g.sql("UPDATE approval SET status = ?, decider_kind = ? WHERE id = ?", status, by, raised["id"])


GATES = {
    "a person approved this content": ({}, "{}\n", True),
    "a person approved another content": ({}, '{"x": 1}\n', False),
    "a person rejected it": ({"status": "rejected"}, "{}\n", False),
    "the gate is open": ({"status": "open"}, "{}\n", False),
    "the lead approved it": ({"by": "lead"}, "{}\n", False),
    "the gate did not show the file": ({"shown": ["requirements.txt"]}, "{}\n", False),
}


@pytest.mark.parametrize(("gate", "text", "passes"), GATES.values(), ids=GATES)
def test_what_a_person_approved_in_a_task_is_not_asked_again(g, gate, text, passes):  # noqa: F811
    approved(g, {"package.json": "{}\n"}, **gate)
    g.on_github({"package.json": text})
    assert (g.take()["outcome"] == "taken") is passes


def test_one_approved_file_does_not_stand_for_another(g):  # noqa: F811
    approved(g, {"package.json": "{}\n"})
    g.on_github({"package.json": "{}\n", "requirements.txt": "x\n"})
    assert g.take()["code"] == "NEEDS_PERSON" and "requirements.txt" in g.note() and "package.json" not in g.note()


def test_an_approved_link_does_not_hide_the_files_behind_it(g):  # noqa: F811
    """`.claude` leads to `cfg`, so a file in `cfg` is a setting of an agent tool. The person saw only the link."""
    run_git(g.work, "checkout", "-q", "-b", "task/T-1")
    (g.work / ".claude").symlink_to("cfg")
    gate_of(g, g.commit({}), config_changed=[".claude"])
    (g.there / ".claude").symlink_to("cfg")
    g.on_github({"cfg/settings.json": "{}\n"})
    was = g.state()
    assert g.take()["code"] == "NEEDS_PERSON" and "cfg/settings.json" in g.note() and g.state() == was
    assert ".claude" not in g.note().replace("cfg/settings.json", "")


@pytest.mark.parametrize("path", ["package.json", ".moshpit/gates.yaml"])
def test_an_approval_ends_when_its_commit_is_in_main(g, path):  # noqa: F811
    """A person changed the file since. The old text from GitHub is a new change, also when somebody approved it once."""
    (g.work / ".moshpit").mkdir(exist_ok=True)
    run_git(g.work, "checkout", "-q", "-b", "task/T-1")
    old = g.commit({path: "a: 1\n"})
    gate_of(g, old, **{"dependency_files" if path == "package.json" else "config_changed": [path]})
    run_git(g.work, "merge", "-q", "--ff-only", "task/T-1")
    g.commit({"plan.md": "plan\n"})
    run_git(g.work, "push", "-q", str(g.server), "main")
    run_git(g.there, "pull", "-q", "origin", "main")
    assert g.take()["outcome"] == "same"
    g.commit({path: "a: 2\n"})
    run_git(g.work, "push", "-q", str(g.server), "main")
    run_git(g.there, "pull", "-q", "origin", "main")
    assert g.take()["outcome"] == "same"
    g.on_github({path: "a: 1\n"})
    was = g.state()
    assert g.take()["code"] == "NEEDS_PERSON" and path in g.note() and g.state() == was


def test_an_approved_file_does_not_stand_for_a_link_with_the_same_bytes(g):  # noqa: F811
    approved(g, {"package.json": "cfg"})
    (g.there / "package.json").symlink_to("cfg")
    g.on_github({})
    assert g.take()["code"] == "NEEDS_PERSON"


def test_an_approved_delete_is_not_asked_again(g):  # noqa: F811
    g.commit({"package.json": "{}\n"})
    run_git(g.work, "push", "-q", str(g.server), "main")
    run_git(g.there, "pull", "-q", "origin", "main")
    run_git(g.work, "checkout", "-q", "-b", "task/T-1")
    (g.work / "package.json").unlink()
    gate_of(g, g.commit({}), dependency_files=["package.json"])
    (g.there / "package.json").unlink()
    g.on_github({})
    assert g.take()["outcome"] == "taken" and not (g.work / "package.json").exists()


def test_gate_rules_that_the_project_already_has_ask_nothing(g):  # noqa: F811
    (g.work / ".moshpit").mkdir(exist_ok=True)
    g.commit({".moshpit/gates.yaml": "a: 1\n"})
    sha = g.on_github({".moshpit/gates.yaml": "a: 1\n", "a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and sha in run_git(g.work, "rev-list", "main").split()


# ---------------------------------------------------------------- a credential on GitHub: a warning, no stop


def warning(g):
    return [e["text"] for e in github_main.on_page(g.conn, g.project)]


@pytest.mark.parametrize("removed", [False, True])
def test_a_credential_is_taken_with_a_warning_that_names_the_file_and_the_kind(g, removed):  # noqa: F811
    g.on_github({"settings.txt": f"token = {TOKEN}\n"})
    if removed:  # it is still in the history there
        g.on_github({"settings.txt": "token = x\n"})
    assert g.take()["outcome"] == "taken"
    [text] = warning(g)
    assert "settings.txt" in text and "GitHub token" in text and "already on that server" in text and "Replace the key" in text
    assert TOKEN not in text and "public" not in text
    assert TOKEN not in str(g.sql_all("SELECT detail FROM audit_event"))


@pytest.mark.parametrize("where", ["message", "name"])
def test_a_credential_in_a_message_or_a_file_name_is_not_repeated(g, where):  # noqa: F811
    g.on_github({f"{TOKEN}.txt" if where == "name" else "a.txt": "a\n"}, TOKEN if where == "message" else "x")
    g.take()
    [text] = warning(g)
    assert TOKEN not in text and f"in a {'commit message' if where == 'message' else 'file name'}" in text


def test_a_credential_is_warned_about_once_and_until_the_next_commit(g):  # noqa: F811
    g.on_github({"settings.txt": f"{TOKEN}\n"})
    rows = "SELECT 1 FROM audit_event WHERE action = 'github main credential'"
    g.take()
    g.take()
    assert len(warning(g)) == 1 and len(g.sql_all(rows)) == 1
    g.on_github({"a.txt": "a\n"})
    g.take()
    assert warning(g) == [] and len(g.sql_all(rows)) == 1


def test_a_warning_shows_also_while_the_commit_waits_for_a_person(g):  # noqa: F811
    g.on_github({"package.json": "{}\n", "settings.txt": f"{TOKEN}\n"})
    for _ in range(2):
        assert g.take()["code"] == "NEEDS_PERSON"
    assert len(warning(g)) == 2 and len(g.sql_all("SELECT 1 FROM audit_event WHERE action = 'github main credential'")) == 1


def test_a_history_that_cannot_be_checked_is_on_the_page_until_it_is_checked(g, monkeypatch):  # noqa: F811
    def broken(*args, **kw):
        raise push_scan.ScanFailed(push_scan.ScanFailed.TOO_LONG)
    g.on_github({"package.json": "{}\n"})  # it waits, so the next look checks the same commit
    with monkeypatch.context() as m:
        m.setattr(push_scan, "credentials_in_clone", broken)
        for _ in range(2):
            g.take()
            assert "took too long" in warning(g)[1]
    g.take()
    assert len(warning(g)) == 1 and "package.json" in warning(g)[0]  # checked in full now
    with monkeypatch.context() as m:
        m.setattr(push_scan, "credentials_in_clone", broken)
        g.take()
    assert "took too long" in warning(g)[1]


def test_each_commit_that_cannot_be_checked_is_on_the_page(g, monkeypatch):  # noqa: F811
    def broken(*args, **kw):
        raise push_scan.ScanFailed(push_scan.ScanFailed.TOO_LONG)
    rows = "SELECT 1 FROM audit_event WHERE action = 'github main credential'"
    for n in (1, 2, 3):
        g.on_github({f"{n}.txt": "x\n"})
        with monkeypatch.context() as m:
            m.setattr(push_scan, "credentials_in_clone", broken)
            assert g.take()["outcome"] == "taken"
        assert g.take()["outcome"] == "same"  # nothing new to check: the commit is still an unchecked one
        assert "took too long" in warning(g)[0] and len(warning(g)) == 1 and len(g.sql_all(rows)) == n


def test_a_credential_that_the_server_has_does_not_stop_the_push_of_a_task(g):  # noqa: F811
    g.commit({"plan.md": "plan\n"})  # so main gets a merge commit
    g.on_github({"settings.txt": f"{TOKEN}\n"})
    assert g.take()["outcome"] == "taken"
    sha = g.task()
    assert g.push()["outcome"] == "ok" and g.refs()["refs/heads/task/T-1"] == sha
    run_git(g.work, "checkout", "-q", "task/T-1")
    g.imported(g.commit({"mine.txt": f"{TOKEN}\n"}))
    assert g.push()["code"] == "CREDENTIAL"  # one that the server does not have still does


def test_a_warning_stays_when_a_later_commit_brings_the_credential_into_main(g):  # noqa: F811
    g.on_github({"settings.txt": f"{TOKEN}\n"})
    dirty = g.work / "README.md"
    was = dirty.read_text()
    dirty.write_text("a person's work\n")
    assert g.take()["code"] == "REPO_DIRTY" and len(warning(g)) == 2
    dirty.write_text(was)
    g.on_github({"a.txt": "a\n"})
    assert g.take()["outcome"] == "taken" and "settings.txt" in warning(g)[0]
    g.on_github({"b.txt": "b\n"})
    assert g.take()["outcome"] == "taken" and warning(g) == []


def test_every_credential_is_found_with_its_file(g):  # noqa: F811
    run_git(g.work, "checkout", "-q", "-b", "side")
    g.commit({"a b.txt": f"{TOKEN}\n", "b.txt": f"{TOKEN}\n", "c.txt": "AKIA" + "A1" * 8 + "\n", "d.txt": "x\n"})
    sha = g.commit({"d.txt": "y\n"}, f"about {TOKEN}")
    found = {(f.file, f.pattern) for f in push_scan.credentials_in_clone(g.work, g.first, sha)}
    assert found == {("a b.txt", "GitHub token"), ("b.txt", "GitHub token"), ("c.txt", "AWS access key"), ("", "GitHub token")}


# ---------------------------------------------------------------- a merge that could not write


def locked_merge(monkeypatch, repo):
    """Another git holds the index. Git 2.43 then leaves its merge state behind, newer ones stop before it: here every git
    does as 2.43. Returns the lock file."""
    lock, real = Path(repo) / ".git" / "index.lock", merge.git_bytes
    lock.touch()

    def git(where, *args):
        out = real(where, *args)
        if "merge" in args and lock.exists() and args[-1] not in ("--abort", "--quit"):
            for name, text in (("MERGE_HEAD", f"{args[-1]}\n"), ("MERGE_MODE", "no-ff"), ("MERGE_MSG", "FAKE\n")):
                (lock.parent / name).write_text(text)
        return out
    monkeypatch.setattr(merge, "git_bytes", git)
    return lock


def merge_state(repo):
    return sorted(f.name for f in (Path(repo) / ".git").glob("MERGE_*"))


def test_a_merge_that_could_not_write_leaves_no_merge_behind(g, monkeypatch):  # noqa: F811
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    before_it, lock = g.state(), locked_merge(monkeypatch, g.work)
    assert g.take()["code"] == "MERGE_FAILED" and merge_state(g.work) == [] and lock.exists()
    lock.unlink()
    assert g.state() == before_it and g.take()["outcome"] == "taken" and g.note() == ""


def test_a_task_merge_that_could_not_write_leaves_no_merge_behind(gate, monkeypatch):  # noqa: F811
    f, tid, aid = gate
    main, lock = run_git(f.repo, "rev-parse", "main"), locked_merge(monkeypatch, f.repo)
    f.decide(aid)
    lock.unlink()
    assert merge_state(f.repo) == [] and run_git(f.repo, "rev-parse", "main") == main and f.task(tid)["status"] == "stuck"
    merge.require_checkout(str(f.repo), "main")  # the next merge can start


def test_with_a_failing_git_status_the_merge_state_stays(g, monkeypatch):  # noqa: F811
    """No list of changed files is not the same as no changed file."""
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    lock, real = locked_merge(monkeypatch, g.work), merge.git

    def git(where, *args, **kw):
        if args[0] == "status" and merge_state(where):
            return subprocess.CompletedProcess(args, 128, "", "fatal: FAKE")
        return real(where, *args, **kw)
    monkeypatch.setattr(merge, "git", git)
    assert g.take()["code"] == "MERGE_FAILED" and "MERGE_HEAD" in merge_state(g.work)
    lock.unlink()


def test_a_persons_merge_of_the_same_commit_is_not_undone(g, monkeypatch):  # noqa: F811
    sha = g.on_github({"a.txt": "a\n"})
    g.commit({"plan.md": "plan\n"})

    def person():
        run_git(g.work, "merge", "-q", "--no-ff", "--no-commit", sha)
    after(monkeypatch, merge_guard, "in_the_way", person)
    assert g.take()["code"] == "MERGE_FAILED"
    assert run_git(g.work, "rev-parse", "MERGE_HEAD") == sha and (g.work / "a.txt").read_text() == "a\n"


def test_a_persons_merge_that_starts_during_the_call_is_not_undone(g, monkeypatch):  # noqa: F811
    """moshpit's merge could not write, and by the time it looks the merge state is that of a person's other merge."""
    g.commit({"plan.md": "plan\n"})
    g.on_github({"a.txt": "a\n"})
    lock, real, file = g.work / ".git" / "index.lock", merge.git_bytes, g.work / ".git" / "MERGE_HEAD"
    lock.touch()

    def git(where, *args):
        out = real(where, *args)
        if "merge" in args and lock.exists():
            lock.unlink()
            file.write_text(f"{g.first}\n")
        return out
    monkeypatch.setattr(merge, "git_bytes", git)
    assert g.take()["code"] == "MERGE_FAILED" and file.read_text() == f"{g.first}\n"


def test_a_merge_that_changed_files_and_cannot_be_undone_stays_visible(g, monkeypatch):  # noqa: F811
    """Without its merge state the half merged files would look like a person's own work."""
    g.commit({"README.md": "here\n"})
    sha = g.on_github({"README.md": "there\n"})
    preview, real, lock = merge_guard.preview, merge.git_bytes, g.work / ".git" / "index.lock"
    monkeypatch.setattr(merge_guard, "preview", lambda *args: replace(preview(*args), conflict=False))  # it missed one

    def git(where, *args):
        out = real(where, *args)
        if "merge" in args and args[-1] == sha:
            lock.touch()  # another git starts now, so the abort cannot run
        return out
    monkeypatch.setattr(merge, "git_bytes", git)
    assert g.take()["code"] == "MERGE_FAILED"
    lock.unlink()
    assert run_git(g.work, "rev-parse", "MERGE_HEAD") == sha and g.take()["code"] == "REPO_DIRTY"
