"""A task push whose network call hangs holds up no write. The remote is a local bare repo behind a fake ssh."""

import subprocess
import threading

import pytest
import yaml

from moshpit import db, gitsafe
from moshpit.flow import discovery, plan
from moshpit.integrations import config, push
from tests.conftest import fake_push_files, run_git
from tests.flow_env import PLAN
from tests.test_flow import build_flow, build_one  # noqa: F401  (fixture and helper)
from tests.waiting import until

URL = "git@forge.invalid:org/repo.git"
BRANCH = "task/T-99"
# Like sshd: serve the git command on the bare repo. The first call of `@HOLD@` waits for the release file.
FAKE_SSH = """#!/bin/sh
for a; do cmd=$a; done
case "$cmd" in git-upload-pack*) op=upload-pack ;; *) op=receive-pack ;; esac
if [ "$op" = @HOLD@ ] && mkdir '@DIR@/held' 2>/dev/null; then
  i=0
  while [ ! -e '@DIR@/release' ] && [ $i -lt 1800 ]; do sleep 0.05; i=$((i+1)); done
fi
exec git "$op" '@BARE@'
"""
HANGS = pytest.mark.parametrize("hold", ["upload-pack", "receive-pack"], ids=["ls-remote", "push"])


class Forge:
    """The project repo pushes `task/*` to a bare repo; one network call hangs until `release`."""

    def __init__(self, f, folder, hold, monkeypatch):
        self.f, self.dir = f, folder / "forge"
        self.dir.mkdir()
        self.bare = self.dir / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        ssh = self.dir / "ssh"
        ssh.write_text(FAKE_SSH.replace("@HOLD@", hold).replace("@DIR@", str(self.dir)).replace("@BARE@", str(self.bare)))
        ssh.chmod(0o755)
        monkeypatch.setattr(gitsafe, "SSH", str(ssh))  # the runner's test seam
        run_git(f.repo, "remote", "add", "origin", URL)
        run_git(f.repo, "branch", BRANCH, "main")
        flow = f.c.app.state.flow
        with flow.conn() as c:
            self.project = dict(flow.project(c, "demo"))
            data = config.data_dir_of(c)
        key = fake_push_files(self.dir, data, "demo")
        (data / "integrations.yaml").write_text(yaml.safe_dump(
            {"demo": {"push": {"remote": URL, "key": key, "branches": ["task/*"]}}}))
        self.results: dict = {}
        self.threads: list[threading.Thread] = []

    def connect(self):
        return db.connect(self.f.c.app.state.db_path)

    def start(self, name, work):
        t = threading.Thread(target=lambda: self.results.__setitem__(name, work()), daemon=True)
        self.threads.append(t)
        t.start()
        return t

    def push(self):
        con = self.connect()
        try:
            return push.push_task_branch(con, self.project, "T-99")
        finally:
            con.close()

    def hang_a_push(self):
        t = self.start("hung", self.push)
        until((self.dir / "held").exists, "the push reached the network")
        return t

    def move_branch(self):
        old = run_git(self.f.repo, "rev-parse", BRANCH)
        new = run_git(self.f.repo, "commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "more work")
        run_git(self.f.repo, "update-ref", f"refs/heads/{BRANCH}", new)
        return old, new

    def remote_sha(self):
        return run_git(self.bare, "rev-parse", "--verify", BRANCH)

    def release(self):
        (self.dir / "release").touch()
        for t in self.threads:
            t.join(60)


@HANGS
def test_a_hanging_task_push_holds_up_no_merge_verdict_or_plan_write(build_flow, tmp_path, monkeypatch, hold):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    approval = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    forge = Forge(f, tmp_path, hold, monkeypatch)

    def writes():
        merged = f.decide(approval)
        con = forge.connect()
        try:
            verdict = discovery.write_verdict(con, None, forge.project, True, "Good enough.", [], actor_id="A-01")
            con.commit()
            planned = plan.write_plan(con, None, forge.project, PLAN, agent_id=None)
        finally:
            con.close()
        return merged, verdict, planned

    hung = forge.hang_a_push()
    pushed_sha, _ = forge.move_branch()  # the branch gets a new commit while the push is on the network
    try:
        writer = forge.start("writes", writes)
        writer.join(20)  # they take well under a second; a writer that waits for the push is still here after this
        assert not writer.is_alive(), "a write waited for the hanging push"
        assert hung.is_alive(), "the push was to hang all through the writes"
        assert "writes" in forge.results, "a write failed"
        merged = forge.results["writes"][0]
        assert merged.json()["effects"]["merge"]["outcome"] == "merged", merged.text
    finally:
        forge.release()
    assert forge.results["hung"]["outcome"] == "ok"
    assert forge.remote_sha() == pushed_sha  # the commit read before the push, not the branch as it is now


def test_a_late_push_of_an_older_commit_is_refused_and_never_forced(build_flow, tmp_path, monkeypatch):
    forge = Forge(build_flow, tmp_path, "receive-pack", monkeypatch)
    hung = forge.hang_a_push()
    _old, new = forge.move_branch()
    try:
        second = forge.start("second", forge.push)
        second.join(20)
        assert not second.is_alive(), "the second push waited for the hanging one"
        assert forge.results["second"]["outcome"] == "ok" and hung.is_alive()
    finally:
        forge.release()
    assert forge.results["hung"]["outcome"] == "refused" and "fast-forward" in forge.results["hung"]["reason"]
    assert forge.remote_sha() == new
