"""The sandboxed import of the agent clone's main into the mirror, by sha. The upload side runs in the real sandbox
(the tests are skipped where bubblewrap cannot start); the mirror lives in a tmp data dir. FAKE values only."""

import ast
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, mirror_import, sandbox
from tests.conftest import init_repo, run_git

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
    assert gitsafe.run_mirror(made, "update-ref", "refs/moshpit/incoming/main", tree).returncode == 0
    assert imp(data, clone) == run_git(clone, "rev-parse", "HEAD")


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


def test_only_the_incoming_ref_can_be_deleted():
    sha = "a" * 40
    gitsafe.guard_call("mirror", ["update-ref", "-d", "refs/moshpit/incoming/main"])
    for name in ("refs/heads/main", "refs/moshpit/holding/main", "refs/moshpit/incoming/a/b"):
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


def _strings(tree: ast.AST) -> list[tuple[str, int]]:
    return [(n.value, n.lineno) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def test_no_code_but_the_sandboxed_import_fetches():
    """Structural: a fetch, pull or clone word given to a git runner or put in an argv, and any --upload-pack, exists
    only inside `gitsafe.fetch_import`."""
    words = {"fetch", "pull", "clone"}
    runners = {"run", "run_mirror", "run_remote", "run_agent", "_git", "_run"}
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        allowed = range(0)
        for n in ast.walk(tree):
            if path.name == "gitsafe.py" and isinstance(n, ast.FunctionDef) and n.name == "fetch_import":
                allowed = range(n.lineno, (n.end_lineno or n.lineno) + 1)
        hits = [(v, line) for v, line in _strings(tree) if v.startswith("--upload-pack")]
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in runners:
                hits += [(a.value, a.lineno) for a in n.args if isinstance(a, ast.Constant) and a.value in words]
            if isinstance(n, (ast.List, ast.Tuple)) and n.elts:
                first = n.elts[0]
                if isinstance(n, ast.List) and isinstance(first, ast.Constant) and first.value in words:
                    hits.append((first.value, n.lineno))
                if any(isinstance(e, ast.Constant) and e.value in ("git", "/usr/bin/git") for e in n.elts):
                    hits += [(e.value, e.lineno) for e in n.elts if isinstance(e, ast.Constant) and e.value in words]
        found += [f"{path.name}:{line} {value}" for value, line in hits if line not in allowed]
    assert found == []
    assert os.path.isfile(SRC / "upload_pack_wrapper.py")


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
