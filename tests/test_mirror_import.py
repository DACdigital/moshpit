"""The sandboxed import of the agent clone's main into the mirror, by sha. The upload side runs in the real sandbox
(the tests are skipped where bubblewrap cannot start); the mirror lives in a tmp data dir. FAKE values only."""

import ast
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, mirror_import, sandbox
from moshpit.flow.gitio import REPO_LOCK, git
from tests.conftest import init_repo, run_git
from tests.waiting import until

needs_sandbox = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")
PID = "toy"
HOLDING = "refs/moshpit/holding/main"
SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"


@pytest.fixture
def data(tmp_path) -> Path:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    return d


@pytest.fixture
def made(data) -> Path:
    return mirror.create(data, PID, "main", repo_path=None)


@pytest.fixture
def clone(tmp_path) -> Path:
    return init_repo(tmp_path / "proj")


def imp(data, clone, **kw) -> str:
    return mirror_import.import_main(data, PID, "main", repo_path=clone, **kw)


def ref(m: Path, name: str) -> str:
    return gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[name]).stdout.strip()


def has(m: Path, sha: str) -> bool:
    return gitsafe.run_mirror(m, "cat-file", "-e", refs=[sha]).returncode == 0


def refused(data, clone, category: str) -> None:
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp(data, clone)
    assert e.value.category == category
    assert str(data) not in str(e.value) and str(clone) not in str(e.value)


def nothing_imported(data, made) -> None:
    assert ref(made, HOLDING) == "" and ref(made, "refs/heads/main") == ""
    assert ref(made, "refs/moshpit/incoming/main") == ""
    assert mirror.status(data, PID, "main").state == "ok"


# ---------------------------------------------------------------- the import


@needs_sandbox
def test_the_clone_main_lands_in_the_holding_ref_with_its_history_and_main_stays_unset(data, made, clone):
    first = run_git(clone, "rev-parse", "HEAD")
    run_git(clone, "gc", "-q")  # packed objects, then a loose one
    (clone / "b.txt").write_text("b\n")
    run_git(clone, "add", ".")
    run_git(clone, "commit", "-q", "-m", "second")
    head = run_git(clone, "rev-parse", "HEAD")
    assert imp(data, clone) == head
    assert ref(made, HOLDING) == head and ref(made, "refs/heads/main") == ""
    assert has(made, first)
    assert ref(made, "refs/moshpit/incoming/main") == ""
    assert gitsafe.run_mirror(made, "fsck", "--strict").returncode == 0


@needs_sandbox
@pytest.mark.parametrize("name", ["pro ject", "it's; $(touch ran)", "-dash", "zażółć", "a%41b"])
def test_odd_characters_in_the_paths_change_nothing(tmp_path, name, monkeypatch):
    root = tmp_path / name
    root.mkdir()
    data = root / "data"
    data.mkdir(mode=0o700)
    data.chmod(0o700)
    mirror.create(data, PID, "main", repo_path=None)
    clone = init_repo(root / "proj")
    scratch = root / "tmp dir's"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))  # the upload command names a file under the temp dir
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")
    assert not list(tmp_path.rglob("ran"))


@needs_sandbox
def test_a_second_run_keeps_the_held_sha_even_when_the_clone_has_moved(data, made, clone):
    head = imp(data, clone)
    run_git(clone, "commit", "-q", "--allow-empty", "-m", "later")
    assert imp(data, clone) == head
    assert ref(made, HOLDING) == head


@needs_sandbox
def test_a_mirror_that_has_a_main_is_not_imported_into(data, made, clone):
    head = imp(data, clone)
    assert gitsafe.run_mirror(made, "update-ref", "refs/heads/main", head).returncode == 0
    refused(data, clone, "main_set")


@needs_sandbox
def test_a_holding_ref_that_cannot_be_written_is_a_refusal_not_a_success(data, made, clone):
    tree = gitsafe.run_mirror(made, "mktree", input="").stdout.strip()
    assert gitsafe.run_mirror(made, "update-ref", f"{HOLDING}/x", tree).returncode == 0  # blocks the ref's own name
    refused(data, clone, "import_failed")
    assert ref(made, HOLDING) == ""


@needs_sandbox
def test_a_left_over_incoming_ref_does_not_block_a_new_import(data, made, clone):
    tree = gitsafe.run_mirror(made, "mktree", input="").stdout.strip()
    stale = run_git(made, "commit-tree", tree, "-m", "unrelated")  # a fetch over it would be a non-fast-forward
    assert gitsafe.run_mirror(made, "update-ref", "refs/moshpit/incoming/main", stale).returncode == 0
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")


LEFTOVERS = ["objects/pack/tmp_pack_abc123", "objects/pack/tmp_idx_abc123", "objects/ab/tmp_obj_abc123",
             "objects/pack/pack-abc123.keep", "refs/moshpit/incoming/main.lock"]


@needs_sandbox
def test_what_a_killed_fetch_leaves_behind_is_removed(data, made, clone):
    for name in LEFTOVERS:
        (made / name).parent.mkdir(parents=True, exist_ok=True)
        (made / name).write_text("partial\n")
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp(data, clone, timeout=0.001)
    assert e.value.category == "git_failed"
    assert [n for n in LEFTOVERS if (made / n).exists()] == []
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")


@needs_sandbox
def test_a_ref_lock_left_by_a_crash_does_not_fail_the_next_import(data, made, clone):
    lock = made / "refs" / "moshpit" / "incoming" / "main.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_a_time_limit_that_is_no_positive_number_is_refused_before_the_clone_is_read(tmp_path, data, made, timeout):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp(data, tmp_path / "no-such-repo", timeout=timeout)
    assert e.value.category == "bad_timeout"


# ---------------------------------------------------------------- the fetch on its own: the sha read does not guard it


def _direct(made, repo, sha, data):
    return gitsafe.fetch_import(made, repo, sha, "refs/moshpit/incoming/main", data_dir=data)


def _borrow(clone: Path, other: Path, sha: str) -> None:
    """Make `sha` of `other` the clone's main through alternates."""
    info = clone / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(f"{other}/.git/objects\n")
    (clone / ".git" / "refs" / "heads" / "main").write_text(sha + "\n")


@needs_sandbox
def test_the_upload_side_of_the_fetch_cannot_see_a_repo_outside_the_project(tmp_path, data, made, clone):
    other, secret = _other_repo(tmp_path / "other")
    _borrow(clone, other, secret)
    assert _direct(made, clone, secret, data).returncode != 0
    assert not has(made, secret)


@needs_sandbox
def test_the_upload_side_of_the_fetch_cannot_see_the_data_dir_even_inside_the_project(clone):
    data = clone / "moshpit-data"
    data.mkdir(mode=0o700)
    data.chmod(0o700)
    made = mirror.create(data, PID, "main", repo_path=None)
    other, secret = _other_repo(data / "other")
    _borrow(clone, other, secret)
    assert _direct(made, clone, secret, data).returncode != 0
    assert not has(made, secret)


@needs_sandbox
def test_the_sha_is_fetched_even_when_main_moved_after_it_was_read(data, made, clone):
    read = run_git(clone, "rev-parse", "HEAD")
    run_git(clone, "commit", "-q", "--amend", "-m", "moved on")
    assert _direct(made, clone, read, data).returncode == 0
    assert ref(made, "refs/moshpit/incoming/main") == read


@needs_sandbox
def test_a_clone_without_the_main_branch_is_refused(data, made, clone):
    run_git(clone, "branch", "-m", "other")
    refused(data, clone, "no_branch")
    nothing_imported(data, made)


@needs_sandbox
def test_a_replace_ref_in_the_clone_changes_nothing_of_what_is_imported(data, made, clone):
    head = run_git(clone, "rev-parse", "HEAD")
    other = run_git(clone, "commit-tree", "HEAD^{tree}", "-m", "stand-in")
    run_git(clone, "replace", head, other)
    assert imp(data, clone) == head
    assert not has(made, other)
    assert "init" in gitsafe.run_mirror(made, "cat-file", "-p", refs=[head]).stdout


# ---------------------------------------------------------------- what an agent can do to the clone


def _other_repo(path: Path) -> tuple[Path, str]:
    other = init_repo(path)
    (other / "secret.txt").write_text("secret of another repo\n")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "secret")
    return other, run_git(other, "rev-parse", "HEAD")


@needs_sandbox
@pytest.mark.parametrize("where", ["a repo outside the project", "the data dir"])
def test_alternates_out_of_the_project_bring_nothing_in(tmp_path, data, made, clone, where):
    root = tmp_path if where == "a repo outside the project" else data
    other, secret = _other_repo(root / "other")
    info = clone / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(f"{other}/.git/objects\n")
    (clone / ".git" / "refs" / "heads" / "main").write_text(secret + "\n")
    refused(data, clone, "no_branch")
    assert not has(made, secret)
    nothing_imported(data, made)


@needs_sandbox
def test_a_symlinked_object_store_out_of_the_project_brings_nothing_in(tmp_path, data, made, clone):
    other, secret = _other_repo(tmp_path / "other")
    shutil.rmtree(clone / ".git" / "objects")
    (clone / ".git" / "objects").symlink_to(other / ".git" / "objects")
    (clone / ".git" / "refs" / "heads" / "main").write_text(secret + "\n")
    with pytest.raises(mirror.MirrorUnavailable):
        imp(data, clone)
    assert not has(made, secret)
    nothing_imported(data, made)


@needs_sandbox
def test_a_repo_the_sandbox_will_not_bind_is_not_reported_as_a_missing_sandbox(data, made, clone, monkeypatch):
    monkeypatch.setenv("HOME", str(clone))  # HOME is never bound
    refused(data, clone, "agent_repo")


@needs_sandbox
def test_a_git_dir_that_is_a_link_to_another_repo_is_refused(tmp_path, data, made, clone):
    other, secret = _other_repo(tmp_path / "other")
    shutil.rmtree(clone / ".git")
    (clone / ".git").symlink_to(other / ".git")
    refused(data, clone, "agent_repo")
    assert not has(made, secret)


@needs_sandbox
def test_a_shallow_clone_is_refused_and_the_mirror_stays_usable(tmp_path, data, made, clone):
    run_git(clone, "commit", "-q", "--allow-empty", "-m", "second")
    shallow = tmp_path / "shallow"
    run_git(tmp_path, "clone", "-q", "--depth=1", f"file://{clone}", str(shallow))
    refused(data, shallow, "import_failed")
    assert not (made / "shallow").exists()
    nothing_imported(data, made)


@needs_sandbox
def test_a_malformed_commit_is_refused_by_the_object_check(data, made, clone):
    tree = run_git(clone, "rev-parse", "HEAD^{tree}")
    (clone / "bad").write_text(f"tree {tree}\nauthor broken\ncommitter broken\n\nbad\n")
    bad = run_git(clone, "hash-object", "-t", "commit", "-w", "--literally", "bad")
    run_git(clone, "update-ref", "refs/heads/main", bad)
    refused(data, clone, "import_failed")
    assert not has(made, bad)
    nothing_imported(data, made)


@needs_sandbox
def test_programs_the_clone_config_names_never_run_on_the_host(tmp_path, data, made, clone):
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    prog.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("pre-auto-gc", "reference-transaction", "post-checkout"):
        shutil.copy(prog, hooks / name)
    with (clone / ".git" / "config").open("a") as f:
        f.write(f"[core]\n\tfsmonitor = {prog}\n\thooksPath = {hooks}\n\tsshCommand = {prog}\n"
                f"[uploadpack]\n\tpackObjectsHook = {prog}\n")
    assert imp(data, clone) == run_git(clone, "-c", "core.fsmonitor=", "rev-parse", "HEAD")
    assert not marker.exists()


def test_without_a_sandbox_nothing_is_read(tmp_path, data, made, clone, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    refused(data, clone, "no_sandbox")
    monkeypatch.undo()
    nothing_imported(data, made)


@needs_sandbox
def test_a_time_limit_ends_the_import_with_nothing_held(data, made, clone):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp(data, clone, timeout=0.001)
    assert e.value.category == "git_failed"
    nothing_imported(data, made)


# ---------------------------------------------------------------- the only way host git fetches


def test_the_upload_operation_runs_upload_pack_on_the_clone_and_nothing_else():
    gitsafe.guard_call("agent", ["upload-pack", "--strict", ".git"], operation="upload")
    for args in (["upload-pack", ".git"], ["upload-pack", "--strict", "/elsewhere"], ["upload-pack", "--strict", ".."],
                 ["rev-parse", "HEAD"], ["fetch"]):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("agent", args, operation="upload")
    assert gitsafe.agent_mounts("upload", Path("/p")) == {"cwd_rw": False, "ro": [Path("/p")], "rw": []}


def test_only_moshpits_own_passing_refs_can_be_deleted():
    sha = "a" * 40
    for name in ("refs/moshpit/incoming/main", "refs/moshpit/holding/main", "refs/moshpit/forge/main",
                 "refs/moshpit/compared/main"):
        gitsafe.guard_call("mirror", ["update-ref", "-d", name])
    for name in ("refs/heads/main", "refs/moshpit/holding/other", "refs/moshpit/incoming/a/b"):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("mirror", ["update-ref", "-d", name])
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.guard_call("mirror", ["update-ref", "-d", "refs/moshpit/incoming/main", sha])


@pytest.mark.parametrize("sha,dest", [("HEAD", "refs/moshpit/incoming/main"), ("a" * 40, "refs/heads/main"),
                                      ("+" + "a" * 40, "refs/moshpit/incoming/main")])
def test_the_fetch_takes_a_full_sha_and_an_incoming_ref_only(made, clone, data, sha, dest):
    with pytest.raises(gitsafe.ArgRefused):
        gitsafe.fetch_import(made, clone, sha, dest, data_dir=data)


def _fetch(made, clone, data):
    return gitsafe.fetch_import(made, clone, "a" * 40, "refs/moshpit/incoming/main", data_dir=data)


def test_the_fetch_itself_refuses_to_run_without_a_sandbox(tmp_path, made, clone, data, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(gitsafe.SandboxUnavailable):
        _fetch(made, clone, data)


@needs_sandbox
def test_the_fetch_itself_refuses_a_directory_that_is_no_checkout(tmp_path, made, data):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(gitsafe.AgentRepoRefused):
        _fetch(made, plain, data)


@needs_sandbox
def test_the_fetch_itself_refuses_a_repo_that_the_sandbox_will_not_bind(made, clone, data, monkeypatch):
    monkeypatch.setenv("HOME", str(clone))  # HOME is never bound
    with pytest.raises(gitsafe.AgentRepoRefused):
        _fetch(made, clone, data)


FETCH_WORDS = {"fetch", "pull", "clone"}
FETCH_PAIRS = {("remote", "update"), ("submodule", "update")}
FETCHERS = {("gitsafe.py", "fetch_import"), ("gitsafe.py", "fetch_to_project"), ("mirror_remote.py", "fetch_main")}


def _words(elements: list[ast.expr]) -> list[object]:
    """The constants of an argument list or a sequence, a starred literal spread out; None for anything computed."""
    out: list[object] = []
    for e in elements:
        if isinstance(e, ast.Starred) and isinstance(e.value, (ast.List, ast.Tuple)):
            out += _words(e.value.elts)
        else:
            out.append(e.value if isinstance(e, ast.Constant) else None)
    return out


def fetches(source: str, name: str) -> list[str]:
    """Every place in `source` (a file called `name`) that can make git fetch: the word as a positional argument of any
    call or the first word of a tuple passed to one, an argv that starts with it or names git, the two-word forms, and --upload-pack. Nothing inside
    the functions of FETCHERS counts. Known limit: an argv computed at run time (a variable, a join) is not seen."""
    tree = ast.parse(source)
    allowed: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and (name, n.name) in FETCHERS:
            allowed |= set(range(n.lineno, (n.end_lineno or n.lineno) + 1))
    found: list[tuple[int, str]] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("--upload-pack"):
            found.append((n.lineno, n.value))
        if isinstance(n, ast.Call):
            words = _words(n.args)
            found += [(n.lineno, w) for w in words if isinstance(w, str) and w in FETCH_WORDS]
            firsts = [_words(a.elts[:1]) for a in n.args if isinstance(a, ast.Tuple)]
            found += [(n.lineno, w) for f in firsts for w in f if isinstance(w, str) and w in FETCH_WORDS]
        elif isinstance(n, (ast.List, ast.Tuple)):
            words = _words(n.elts)
            starts = isinstance(n, ast.List) and words[:1] and words[0] in FETCH_WORDS
            if starts or {"git", "/usr/bin/git"} & {w for w in words if isinstance(w, str)}:
                found += [(n.lineno, w) for w in words if isinstance(w, str) and w in FETCH_WORDS]
        else:
            continue
        if isinstance(n, (ast.Call, ast.List, ast.Tuple)):
            found += [(n.lineno, " ".join(p)) for p in zip(words, words[1:], strict=False) if p in FETCH_PAIRS]
    return [f"{name}:{line} {word}" for line, word in found if line not in allowed]


@pytest.mark.parametrize("source", [
    'gitsafe.run(r, "fetch", "origin")', 'gitio.git(r, "fetch", "origin")', 'git(r, "pull")', 'anything(r, "clone", url)',
    'gitsafe.run(r, *("fetch", "origin"))', '_run(m, ("fetch", "--no-tags"), words)', 'gitsafe.run(r, "remote", "update")', 'git(r, "submodule", "update")',
    'argv = ["fetch", url]', 'argv = ["git", "-C", r, "fetch"]', 'argv = ["git", "remote", "update"]',
    'argv = ["x", "--upload-pack=y"]',
])
def test_the_fetch_detector_sees_each_form(source):
    assert fetches(source, "new.py")


@pytest.mark.parametrize("source", [
    'gitsafe.run(r, "remote", "get-url", "origin")', 'if sub in ("fetch", "pull"): pass', 'out = {"fetch": None}',
    'f(fetch=True)', 'git(r, "status")',
])
def test_the_fetch_detector_leaves_other_code_alone(source):
    assert not fetches(source, "new.py")


def test_no_code_but_the_listed_functions_fetches():
    """`fetch_import` reads the agent repo; `mirror_remote.fetch_main` reads the forge, over `run_remote`; `fetch_to_project`
    reads the mirror, where no agent writes."""
    found = [hit for path in sorted(SRC.rglob("*.py")) for hit in fetches(path.read_text(), path.name)]
    assert found == []
    assert fetches((SRC / "mirror_remote.py").read_text(), "elsewhere.py")  # the forge's is seen, allowed by name
    assert os.path.isfile(SRC / "upload_pack_wrapper.py")


@needs_sandbox
def test_an_import_over_the_size_cap_is_its_own_refusal(data, made, clone, monkeypatch):
    monkeypatch.setattr(gitsafe, "IMPORT_MAX_BYTES", 10)
    refused(data, clone, "too_large")
    nothing_imported(data, made)


# ---------------------------------------------------------------- a task branch


TASK = "t1"
TASK_REF = f"refs/heads/task/{TASK}"


@pytest.fixture
def based(data, made, clone) -> str:
    """The mirror has the clone's first commit as its main; its sha."""
    head = imp(data, clone)
    assert gitsafe.run_mirror(made, "update-ref", "refs/heads/main", head).returncode == 0
    return head


def imp_task(data, clone, task_id=TASK, **kw) -> str:
    return mirror_import.import_task(data, PID, task_id, "main", repo_path=clone, **kw)


def commit(clone: Path, message: str, *extra: str) -> str:
    run_git(clone, "commit", "-q", "--allow-empty", "-m", message, *extra)
    return run_git(clone, "rev-parse", "HEAD")


def task_branch(clone: Path) -> str:
    run_git(clone, "checkout", "-q", "-b", f"task/{TASK}")
    return commit(clone, "work")


def task_refused(data, clone, category: str, task_id=TASK) -> None:
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp_task(data, clone, task_id)
    assert e.value.category == category
    assert str(data) not in str(e.value) and str(clone) not in str(e.value)


@needs_sandbox
def test_a_task_branch_lands_in_the_mirror_and_main_does_not_move(data, made, clone, based):
    head = task_branch(clone)
    assert imp_task(data, clone) == head
    assert ref(made, TASK_REF) == head and ref(made, "refs/heads/main") == based
    assert ref(made, f"refs/moshpit/incoming/{TASK}") == ""
    assert gitsafe.run_mirror(made, "fsck", "--strict").returncode == 0


@needs_sandbox
def test_a_later_import_moves_the_task_ref_forward_and_a_repeat_changes_nothing(data, made, clone, based):
    task_branch(clone)
    imp_task(data, clone)
    later = commit(clone, "more")
    assert imp_task(data, clone) == later and ref(made, TASK_REF) == later
    assert imp_task(data, clone) == later and ref(made, TASK_REF) == later


@needs_sandbox
def test_a_task_that_forked_before_the_newest_main_is_still_imported(data, made, clone, based):
    head = task_branch(clone)
    run_git(clone, "checkout", "-q", "main")
    newer = commit(clone, "main moved")
    assert imp_task(data, clone, TASK) == head
    run_git(clone, "branch", "-f", "task/t2", newer)
    imp_task(data, clone, "t2")
    assert gitsafe.run_mirror(made, "update-ref", "refs/heads/main", newer, based).returncode == 0
    run_git(clone, "checkout", "-q", f"task/{TASK}")
    later = commit(clone, "after main moved")
    assert imp_task(data, clone) == later


@needs_sandbox
def test_a_rewritten_task_branch_is_refused_and_the_mirror_keeps_the_old_sha(data, made, clone, based):
    head = task_branch(clone)
    imp_task(data, clone)
    rewritten = commit(clone, "rewritten", "--amend")
    task_refused(data, clone, "not_fast_forward")
    assert ref(made, TASK_REF) == head and rewritten != head
    assert ref(made, f"refs/moshpit/incoming/{TASK}") == ""


@needs_sandbox
def test_a_task_branch_with_no_history_of_main_is_refused(data, made, clone, based):
    run_git(clone, "checkout", "-q", "--orphan", f"task/{TASK}")
    commit(clone, "unrelated")
    task_refused(data, clone, "no_common_history")
    assert ref(made, TASK_REF) == ""


def test_a_mirror_with_no_main_takes_no_task_branch(data, made, clone):
    task_branch(clone)
    task_refused(data, clone, "no_main")
    assert ref(made, TASK_REF) == ""


@needs_sandbox
def test_a_clone_without_the_task_branch_is_refused(data, made, clone, based):
    task_refused(data, clone, "no_task_branch")


@pytest.mark.parametrize("bad", ["", "a/b", "../main", "-a", "_a", "a.b", "a b", "a" * 65, None])
def test_a_task_id_that_is_not_a_plain_name_is_refused(data, made, clone, bad):
    task_refused(data, clone, "bad_task_id", task_id=bad)


@needs_sandbox
def test_a_task_ref_that_cannot_be_written_is_a_refusal(data, made, clone, based):
    task_branch(clone)
    assert gitsafe.run_mirror(made, "update-ref", f"{TASK_REF}/x", based).returncode == 0  # blocks the ref's name
    task_refused(data, clone, "import_failed")
    assert ref(made, f"refs/moshpit/incoming/{TASK}") == ""


@needs_sandbox
def test_a_task_branch_that_points_outside_the_project_brings_nothing_in(tmp_path, data, made, clone, based):
    other, secret = _other_repo(tmp_path / "other")
    info = clone / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(f"{other}/.git/objects\n")
    task_branch(clone)
    (clone / ".git" / "refs" / "heads" / "task" / TASK).write_text(secret + "\n")
    task_refused(data, clone, "no_task_branch")
    assert not has(made, secret) and ref(made, TASK_REF) == ""


def test_merge_base_takes_two_full_shas_only():
    sha = "a" * 40
    gitsafe.guard_call("mirror", ["merge-base", "--is-ancestor", sha, sha])
    gitsafe.guard_call("mirror", ["merge-base", sha, sha])
    for args in (["--is-ancestor", sha], ["--is-ancestor", "HEAD", sha], ["main", sha], ["--all", sha, sha], [sha]):
        with pytest.raises(gitsafe.ArgRefused):
            gitsafe.guard_call("mirror", ["merge-base", *args])


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), True, "5"])
def test_a_task_import_refuses_a_bad_time_limit_before_the_clone_is_read(tmp_path, data, made, timeout):
    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp_task(data, tmp_path / "no-such-repo", timeout=timeout)
    assert e.value.category == "bad_timeout"


@needs_sandbox
def test_what_a_killed_task_fetch_leaves_behind_does_not_fail_the_next_one(data, made, clone, based):
    head = task_branch(clone)
    left = [made / "objects" / "pack" / "tmp_pack_abc123", made / "refs" / "moshpit" / "incoming" / f"{TASK}.lock"]
    for p in left:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("partial\n")
    assert imp_task(data, clone) == head
    assert [p.name for p in left if p.exists()] == []


@needs_sandbox
def test_a_task_ref_that_moved_during_the_import_is_not_overwritten(data, made, clone, based, monkeypatch):
    task_branch(clone)
    real = gitsafe.fetch_import

    def moved(m, *a, **k):
        r = real(m, *a, **k)
        assert gitsafe.run_mirror(m, "update-ref", TASK_REF, based).returncode == 0  # another writer
        return r

    monkeypatch.setattr(gitsafe, "fetch_import", moved)
    task_refused(data, clone, "import_failed")
    assert ref(made, TASK_REF) == based


@needs_sandbox
def test_a_lock_left_on_the_task_ref_does_not_block_the_import(data, made, clone, based):
    head = task_branch(clone)
    lock = made / "refs" / "heads" / "task" / f"{TASK}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    assert imp_task(data, clone) == head
    assert not lock.exists() and ref(made, TASK_REF) == head


@needs_sandbox
def test_a_named_older_commit_of_the_branch_is_taken_and_never_moves_the_ref_back(data, made, based, clone):
    older = task_branch(clone)
    newer = commit(clone, "newer")
    assert mirror_import.task_head(data, TASK, repo_path=clone) == newer
    assert mirror_import.import_task(data, PID, TASK, "main", repo_path=clone, sha=older) == older == ref(made, TASK_REF)
    assert imp_task(data, clone) == newer == ref(made, TASK_REF)
    assert mirror_import.import_task(data, PID, TASK, "main", repo_path=clone, sha=older) == older
    assert ref(made, TASK_REF) == newer
    for bad in ("--all", "main", older[:12], ""):
        with pytest.raises(mirror_import.ImportRefused) as e:
            mirror_import.import_task(data, PID, TASK, "main", repo_path=clone, sha=bad)
        assert e.value.category == "import_failed"


# ---------------------------------------------------------------- an import and other work at the same time


def in_thread(fn) -> tuple[threading.Thread, list]:
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    return t, out


@needs_sandbox
def test_two_imports_of_one_project_wait_for_each_other(data, based, clone, monkeypatch):
    sha = task_branch(clone)
    fetching, go, real = [], threading.Event(), gitsafe.fetch_import

    def fetch(*a, **kw):
        fetching.append(1)
        assert go.wait(60)
        return real(*a, **kw)
    monkeypatch.setattr(gitsafe, "fetch_import", fetch)
    first = in_thread(lambda: imp_task(data, clone))
    until(lambda: fetching, "the first import fetches")
    second = in_thread(lambda: imp_task(data, clone))
    second[0].join(0.5)
    assert second[0].is_alive() and len(fetching) == 1  # it did not start its fetch
    go.set()
    for t, out in (first, second):
        t.join(60)
        assert out == [sha]


def merged(clone: Path) -> None:
    run_git(clone, "checkout", "-q", "main")
    git(clone, "-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-ff", "-m", "merge", f"task/{TASK}")


def merged_and_deleted(clone: Path) -> None:
    merged(clone)
    git(clone, "branch", "-d", f"task/{TASK}")


@needs_sandbox
@pytest.mark.parametrize("when", ["before the fetch", "after the fetch"])
@pytest.mark.parametrize("change", [merged, merged_and_deleted, lambda c: commit(c, "newer")], ids=["merge", "merge and delete", "commit"])
def test_a_merge_or_commit_in_the_same_project_during_an_import_leaves_it_whole(data, made, based, clone, monkeypatch, when, change):
    """The commit is read once and fetched by its id, so the import gives the commit it started with."""
    sha, real = task_branch(clone), gitsafe.fetch_import

    def meanwhile():
        def work():
            with REPO_LOCK:  # as a merge or a plan write does
                change(clone)
            return True
        t, out = in_thread(work)
        t.join(30)
        assert out == [True], "the change waited for the import"

    def fetch(*a, **kw):
        if when == "before the fetch":
            meanwhile()
        r = real(*a, **kw)
        if when == "after the fetch":
            meanwhile()
        return r
    monkeypatch.setattr(gitsafe, "fetch_import", fetch)
    assert imp_task(data, clone) == sha == ref(made, TASK_REF)
    assert "missing" not in run_git(made, "rev-list", "--objects", "--missing=print", sha)
    run_git(made, "fsck", "--strict")
    monkeypatch.setattr(gitsafe, "fetch_import", real)
    if change is not merged_and_deleted:
        assert imp_task(data, clone) == run_git(clone, "rev-parse", f"task/{TASK}") == ref(made, TASK_REF)


@needs_sandbox
def test_a_lock_left_on_the_holding_ref_does_not_block_the_import_of_main(data, made, clone):
    lock = made / "refs" / "moshpit" / "holding" / "main.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")
    assert not lock.exists() and ref(made, HOLDING) == run_git(clone, "rev-parse", "HEAD")


def test_an_import_does_not_start_while_a_push_key_is_unknown(data, made, clone, monkeypatch):
    (data / "integrations.yaml").write_text("other: {push: oops}\n")
    monkeypatch.setattr(gitsafe.sandbox, "available", lambda: (True, ""))
    sha = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    with pytest.raises(gitsafe.SandboxUnavailable) as e:
        _direct(made, clone, sha, data)

    assert "other.push must be a mapping" in str(e.value)


def test_the_import_says_which_push_key_it_waits_for(data, made, clone, monkeypatch):
    (data / "integrations.yaml").write_text("other: {push: oops}\n")
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))

    with pytest.raises(mirror.MirrorUnavailable) as e:
        imp(data, clone)

    assert e.value.category == "push_keys" and "other.push must be a mapping" in str(e.value)
    assert str(data) not in str(e.value)
