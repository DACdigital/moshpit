"""A link planted where moshpit writes leads nowhere: the acceptance, worktree and spec restore writers."""

import asyncio
import os
import resource
import threading

import pytest

from moshpit.flow import acceptance
from moshpit.safe_read import ReadError
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.flow_env import PLAN
from tests.test_acceptance import acc, to_scenario_gate  # noqa: F401  (fixture)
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
    spec = {"item": "R-1", "command": command, "pid": "demo", "scenarios": [{"id": "S1"}]}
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
