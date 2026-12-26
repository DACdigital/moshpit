"""A link planted where moshpit writes or removes leads nowhere: the acceptance, worktree, spec restore, check log,
handoff note and template writers, and the removal of old runs and scratch checkouts."""

import asyncio
import os
import resource
import threading
from pathlib import Path

import pytest

from moshpit import db, sandbox
from moshpit.flow import acceptance, checks
from moshpit.gates.errors import GateError
from moshpit.integrations import forge
from moshpit.safe_read import ReadError, write_bytes_under
from moshpit.template import write_template
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.command_store import set_command
from tests.conftest import run_git
from tests.flow_env import PLAN
from tests.test_acceptance import acc, to_scenario_gate  # noqa: F401  (fixture)
from tests.test_api import client  # noqa: F401  (fixture)
from tests.test_flow import build_flow  # noqa: F401  (fixture)


@pytest.fixture
def outside(tmp_path):
    d = tmp_path / "outside"
    d.mkdir()
    return d


def test_a_linked_scenario_file_is_replaced_not_written_through(acc, outside):  # noqa: F811
    victim = outside / "victim"
    victim.write_text("keep")
    link = acc.repo / ".moshpit" / "scenarios" / "R-1.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(victim)
    to_scenario_gate(acc)
    assert victim.read_text() == "keep"
    assert not link.is_symlink() and "## S1:" in link.read_text()


def test_a_linked_scenarios_folder_is_refused_and_the_po_agent_is_told(acc, outside):  # noqa: F811
    folder = acc.repo / ".moshpit" / "scenarios"
    folder.symlink_to(outside)
    acc.plan_and_approve_specs()
    acc.until(lambda: acc.po_errors, "the refused write")
    assert "scenarios cannot be read" in acc.po_errors[0] and str(acc.repo) not in acc.po_errors[0]
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("command", [
    "mkdir {evidence}/test-s1 && echo x > {evidence}/test-s1/shot.png",  # stops at the evidence copy
    "true",  # no evidence: only result.json is written
], ids=["evidence-copy", "result-json"])
def test_a_linked_evidence_folder_gets_no_file(tmp_path, outside, command):
    wt, data = tmp_path / "wt", tmp_path / "data"
    wt.mkdir()
    item = data / "evidence" / "demo" / "R-1"
    item.mkdir(parents=True)
    (item / "S1").symlink_to(outside)
    spec = {"item": "R-1", "command": ["sh", "-c", command], "pid": "demo", "scenarios": [{"id": "S1"}]}
    with pytest.raises(ReadError):
        acceptance.run({}, spec, wt, data, task_id="T-1", commit=None, timeout=20)
    assert [p for p in outside.rglob("*") if p.is_file()] == []


def test_a_linked_git_info_folder_is_not_written_through(repo, outside):
    info = repo / ".git" / "info"
    if info.exists():
        os.rename(info, repo / ".git" / "info.old")
    (outside / "exclude").write_text("keep\n")
    info.symlink_to(outside)
    with pytest.raises(WorktreeError, match=r"info/exclude"):
        WorktreeManager(repo).create("T-1")
    assert (outside / "exclude").read_text() == "keep\n"
    assert not (repo / ".worktrees").exists()


def test_a_git_info_exclude_that_cannot_be_written_stops_the_create_with_no_path(repo):
    info = repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    before = "# keep\n" * 150_000  # about 1 MiB: the limit below stops no other small write
    (info / "exclude").write_text(before)
    names = sorted(p.name for p in info.iterdir())
    # A file size limit fails the write for root too, where folder permissions do not. Python ignores SIGXFSZ, so
    # the write raises OSError. The new content is longer than the limit.
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(before), limits[1]))
    try:
        with pytest.raises(WorktreeError, match=r"info/exclude: File too large") as e:
            WorktreeManager(repo).create("T-1")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert str(repo) not in str(e.value)
    assert (info / "exclude").read_text() == before and sorted(p.name for p in info.iterdir()) == names
    assert not (repo / ".worktrees").exists()


@pytest.mark.parametrize("plant", [
    lambda path, outside: path.symlink_to(outside / "exclude"),
    lambda path, outside: os.mkfifo(path),
], ids=["link", "fifo"])
def test_an_exclude_file_that_is_no_regular_file_stops_the_create_cleanly(repo, outside, plant):
    (outside / "exclude").write_text("keep\n")
    path = repo / ".git" / "info" / "exclude"
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    plant(path, outside)
    with pytest.raises(WorktreeError, match=r"info/exclude: not a regular file") as e:
        WorktreeManager(repo).create("T-1")
    assert str(repo) not in str(e.value)
    assert (outside / "exclude").read_text() == "keep\n" and not (repo / ".worktrees").exists()


@pytest.mark.parametrize(("plant", "why"), [
    (lambda path: path.mkdir(), "Is a directory"),
    (lambda path: path.write_bytes(b"caf\xe9\n"), "UnicodeDecodeError"),
], ids=["folder", "not-utf-8"])
def test_an_exclude_file_that_cannot_be_read_is_a_409_that_names_it(client, repo, plant, why):  # noqa: F811
    assert client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    task = client.post("/v1/projects/demo/tasks", json={"title": "t"}).json()["id"]
    path = repo / ".git" / "info" / "exclude"
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    plant(path)
    r = client.post(f"/v1/projects/demo/tasks/{task}/worktree")
    assert r.status_code == 409, r.text
    error = r.json()["error"]
    assert error["code"] == "WORKTREE_FAILED" and ".git/info/exclude" in error["message"] and why in error["message"]
    assert str(repo) not in error["message"] and not (repo / ".worktrees").exists()


@pytest.mark.parametrize("place", ["wts", "wts/sub"])
def test_a_worktree_folder_that_became_a_link_gets_no_worktree(repo, outside, place):
    manager = WorktreeManager(repo, worktree_dir="wts/sub")  # its check runs here, before the link is there
    (repo / place).parent.mkdir(exist_ok=True)
    (repo / place).symlink_to(outside)
    with pytest.raises(WorktreeError, match="could not make the worktree folder") as e:
        manager.create("T-1")
    assert str(repo) not in str(e.value)
    assert list(outside.iterdir()) == [] and "task/T-1" not in run_git(repo, "branch")


def evidence_run(tmp_path, command):
    wt, data = tmp_path / "wt", tmp_path / "data"
    wt.mkdir()
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}],
            "command": ["sh", "-c", "printf %s {evidence} > where.txt && mkdir {evidence}/test-s1 && " + command +
                        """ && echo '<testsuite><testcase name="test_s1"/></testsuite>' > {results}"""]}
    return acceptance.run({}, spec, wt, data, task_id="T-1", commit=None, timeout=20)


def test_evidence_over_the_size_cap_is_refused_and_nothing_is_left(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "MAX_EVIDENCE_BYTES", 10)
    with pytest.raises(ReadError, match="FileTooLarge"):
        evidence_run(tmp_path, "printf 12345678901 > {evidence}/test-s1/shot.png")
    assert [p for p in (tmp_path / "data").rglob("*") if p.is_file()] == []
    assert not Path((tmp_path / "wt" / "where.txt").read_text()).parent.exists()  # the run's temp folder


def test_evidence_is_copied_in_chunks_to_a_temp_name(tmp_path, monkeypatch):
    size, chunk = 3 * 1024 * 1024 + 5, 1024 * 1024
    writes, real = [], os.write

    def counting(fd, data):
        if bytes(data[:4]) == b"EEEE":
            writes.append((len(data), list((tmp_path / "data").rglob("shot.png"))))
        return real(fd, data)

    monkeypatch.setattr(os, "write", counting)
    out = evidence_run(tmp_path, f"head -c {size} /dev/zero | tr '\\0' E > {{evidence}}/test-s1/shot.png")
    assert out["ok"]
    assert sum(n for n, _ in writes) == size and max(n for n, _ in writes) <= chunk
    assert [seen for _, seen in writes if seen] == []  # the name appears only when the copy is whole
    (copy,) = (tmp_path / "data").rglob("shot.png")
    assert copy.stat().st_size == size


@pytest.mark.parametrize("length", [234, 255])  # bytes: the longest names leave no room for a longer temp name
def test_evidence_with_a_very_long_file_name_is_stored(tmp_path, length):
    name = "n" * (length - 4) + ".png"
    out = evidence_run(tmp_path, f"echo x > {{evidence}}/test-s1/{name}")
    assert out["ok"]
    assert [p.name for p in (tmp_path / "data").rglob("*.png")] == [name]


class BreaksAfterOneChunk:
    def __init__(self):
        self.sizes = []

    def read(self, n):
        if self.sizes:
            raise OSError(5, "Input/output error")
        self.sizes.append(n)
        return b"half"


def test_a_copy_whose_read_fails_leaves_the_folder_as_it_was(tmp_path):
    (tmp_path / "f").write_text("old")
    reader = BreaksAfterOneChunk()
    with pytest.raises(OSError, match="Input/output error"):
        write_bytes_under(tmp_path, (), "f", reader)
    assert [p.name for p in tmp_path.iterdir()] == ["f"] and (tmp_path / "f").read_text() == "old"
    assert reader.sizes == [1024 * 1024]


def test_a_linked_spec_file_is_replaced_on_withdraw(build_flow, outside):  # noqa: F811
    f = build_flow
    item = PLAN["milestones"][0]["items"][0]
    changed = {"milestones": [{"id": "M1", "name": "Core", "items": [dict(item, spec="1. add(1, 2) returns 3.\n2. x.")]}]}
    go = threading.Event()

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
        while not go.is_set():
            await asyncio.sleep(0.02)
        await tools.plan_write(changed)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.ok(f.decide(f.until(lambda: f.approvals("spec"), "spec gate")[0]["id"]))
    approved = f.get("/specs/R-1").json()["body"]
    go.set()
    gate = f.until(lambda: [a for a in f.approvals("spec") if a["payload"].get("changed")], "changed spec gate")[0]
    victim = outside / "victim"
    victim.write_text("keep")
    path = f.repo / ".moshpit" / "specs" / "R-1.md"
    path.unlink()
    path.symlink_to(victim)
    f.ok(f.decide(gate["id"], "withdraw", note="a mistake"))
    assert victim.read_text() == "keep"
    assert not path.is_symlink() and path.read_text() == approved


SKIPPED = "printf '<testsuite><testcase name=\"test_s1\"><skipped/></testcase></testsuite>' > {results}"


def test_old_runs_behind_a_linked_evidence_folder_are_not_removed(tmp_path, outside):
    for name in ("a", "b"):
        (outside / name).mkdir()
        (outside / name / "result.json").write_text('{"outcome": "pass"}')
    wt, data = tmp_path / "wt", tmp_path / "data"
    wt.mkdir()
    item = data / "evidence" / "demo" / "R-1"
    item.mkdir(parents=True)
    (item / "S1").symlink_to(outside)
    spec = {"item": "R-1", "command": ["sh", "-c", SKIPPED], "pid": "demo", "scenarios": [{"id": "S1"}]}
    with pytest.raises(ReadError):  # a result is stored for every outcome, never through a link
        acceptance.run({}, spec, wt, data, task_id="T-1", commit=None, timeout=20)
    acceptance.prune(data, ("evidence", "demo", "R-1", "S1"))
    assert sorted(p.name for p in outside.iterdir()) == ["a", "b"]


class Bus:
    def publish(self, *a, **k):
        pass


@pytest.fixture
def checked(repo, conn):
    """(project, task) with a worktree in repo/wts, as the checks take them."""
    wt = repo / "wts" / "T-1"
    wt.parent.mkdir()
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p',?,'p',?,?)",
                 (db.new_uid(), str(repo), db.now()))
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, worktree_path, created_by,"
                 " created_at) VALUES ('p','T-1',?,'ph','t','building','task/T-1',?,'t',?)",
                 (db.new_uid(), str(wt), db.now()))
    set_command(conn, "test", "echo ran", pid="p")
    return ({"id": "p", "repo_path": str(repo), "main_branch": "main"},
            dict(conn.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone()))


def test_a_check_log_is_not_written_through_a_linked_folder(tmp_path, repo, conn, checked, outside):
    data = tmp_path / "data"
    (data / "tests").mkdir(parents=True)
    (data / "tests" / "T-1").symlink_to(outside)
    with pytest.raises(GateError) as e:
        checks.run_checks(conn, Bus(), *checked, data)
    assert (e.value.status, e.value.code) == (409, "LOG_NOT_SAVED") and str(tmp_path) not in e.value.message
    assert list(outside.iterdir()) == []
    assert conn.execute("SELECT COUNT(*) FROM test_result").fetchone()[0] == 0
    assert [p.name for p in (repo / "wts").iterdir()] == ["T-1"]  # the scratch checkout is gone


def test_a_check_log_is_saved_in_a_data_folder_that_does_not_exist_yet(tmp_path, conn, checked):
    checks.run_checks(conn, Bus(), *checked, tmp_path / "new" / "data")
    ref = conn.execute("SELECT log_ref FROM test_result").fetchone()[0]
    assert Path(ref).parent == tmp_path / "new" / "data" / "tests" / "T-1" and "ran" in Path(ref).read_text()


def test_the_scratch_checkout_is_not_removed_through_a_link(tmp_path, repo, conn, checked, outside, monkeypatch, caplog):
    def swap(cmd, **kw):  # during the run the folder of the worktrees is replaced by a link
        kept = outside / Path(kw["cwd"]).name
        kept.mkdir()
        (kept / "keep").write_text("keep")
        os.rename(repo / "wts", repo / "wts.old")
        (repo / "wts").symlink_to(outside)
        return sandbox.RunResult(0, "ok", "")
    monkeypatch.setattr(sandbox, "run_project_command", swap)
    checks.run_checks(conn, Bus(), *checked, tmp_path / "data")
    assert len(list(outside.glob("_test-T-1-*/keep"))) == 1
    assert "scratch checkout cleanup skipped: wts cannot be read" in caplog.text and str(repo) not in caplog.text


def test_a_stale_scratch_checkout_is_not_removed_through_a_link(repo, checked, outside, caplog):
    old = outside / "_merge-T-1-dead"
    old.mkdir()
    (old / "keep").write_text("keep")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    os.rename(repo / "wts", repo / "wts.old")
    (repo / "wts").symlink_to(outside)
    checks.merged_with_main(*checked, test=["echo", "ran"], timeout=30)
    assert (old / "keep").read_text() == "keep"
    assert "scratch checkout cleanup skipped: wts cannot be read" in caplog.text


def test_a_scratch_checkout_outside_the_repo_stays_and_the_log_says_so(tmp_path, repo, checked, caplog):
    project, task = checked
    old = tmp_path / "elsewhere" / "_merge-T-1-dead"
    old.mkdir(parents=True)
    os.utime(old, (1_000_000_000, 1_000_000_000))
    task = {**task, "worktree_path": str(old.parent / "T-1")}
    assert checks.merged_with_main(project, task, test=["echo", "ran"], timeout=30)["ok"]
    assert old.exists() and "scratch checkout cleanup skipped" in caplog.text


def test_a_stale_scratch_checkout_goes_when_a_folder_above_the_repo_cannot_be_listed(repo, checked):
    project, task = checked
    old = repo / "wts" / "_merge-T-1-dead"  # git does not know it: only moshpit's own removal takes it
    old.mkdir()
    os.utime(old, (1_000_000_000, 1_000_000_000))
    mode = repo.parent.stat().st_mode
    repo.parent.chmod(0o311)
    try:
        checks.merged_with_main(project, task, test=None, timeout=30)
        assert not old.exists()
    finally:
        repo.parent.chmod(mode)


def test_the_template_writes_no_gitignore_through_a_link(repo, outside):
    (repo / ".gitignore").symlink_to(outside / "new")
    write_template(repo, "Demo")
    assert list(outside.iterdir()) == [] and (repo / ".gitignore").is_symlink()


def test_the_template_keeps_a_gitignore_that_is_there(repo):
    (repo / ".gitignore").write_text("mine\n")
    write_template(repo, "Demo")
    assert (repo / ".gitignore").read_text() == "mine\n"


def test_the_template_refuses_a_dangling_moshpit_link(client, repo, outside):  # noqa: F811
    (repo / ".moshpit").symlink_to(outside / "new")
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PROJECT_CONFLICT", r.text
    assert list(outside.iterdir()) == [] and not (repo / ".gitignore").exists()


@pytest.mark.parametrize("place", ["reviews", "reviews/p", "reviews/p/T-1"])
def test_a_review_file_is_not_written_through_a_linked_folder(tmp_path, outside, place):
    data = tmp_path / "data"
    (data / place).parent.mkdir(parents=True)
    (data / place).symlink_to(outside)
    with pytest.raises(ReadError) as e:
        forge.save_review(data, "p", "T-1", "u1", {"verdict": "approve"})
    assert str(tmp_path) not in str(e.value) and list(outside.iterdir()) == []


def test_a_linked_review_file_is_replaced_not_written_through(tmp_path, outside):
    (outside / "victim").write_text("keep")
    path = tmp_path / "reviews" / "p" / "T-1" / "u1.json"
    path.parent.mkdir(parents=True)
    path.symlink_to(outside / "victim")
    assert forge.save_review(tmp_path, "p", "T-1", "u1", {"summary": "zażółć"}) == path
    assert (outside / "victim").read_text() == "keep" and not path.is_symlink()
    assert forge.load_review(path) == {"summary": "zażółć"}
