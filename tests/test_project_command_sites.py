"""Every site that runs project code goes through moshpit.sandbox.run_project_command, with the command from
moshpit's stored project config, never from the worktree's project.yaml."""

import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from moshpit import commands, sandbox
from moshpit.flow import acceptance, checks, deps, mobilecheck, render
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.worktree import WorktreeManager
from tests.command_store import accept, set_command
from tests.conftest import run_git


class Recorder:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.result = sandbox.RunResult(returncode, stdout, stderr)

    def __call__(self, cmd, *rest, **kw):
        self.calls.append((cmd, kw))
        return self.result

    def kinds(self):
        return [kw["kind"] for _, kw in self.calls]

    def repos(self):
        """The project repo each run names: a worktree's `.git` file is checked against it before anything is bound."""
        return [Path(kw["repo"]) if kw.get("repo") else None for _, kw in self.calls]


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(sandbox, "run_project_command", r)
    return r


def _worktree(repo, tmp_path):
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/x", str(wt), "main")
    return wt


@pytest.mark.parametrize("start", [
    lambda cmd, cwd: sandbox.run_project_command(cmd, kind="test", cwd=cwd, timeout=20),
    lambda cmd, cwd: sandbox.spawn_group(cmd, cwd=cwd, stdout=subprocess.DEVNULL).wait()], ids=["run", "spawn"])
def test_a_command_line_as_text_is_refused_and_does_not_run(tmp_path, start):
    work = tmp_path / "work"  # a folder of its own: the first sandbox probe of a process makes a data dir in tmp_path
    work.mkdir()
    for text in ("echo x > ran.txt", b"echo x > ran.txt"):
        with pytest.raises(TypeError, match="a list of arguments"):
            start(text, work)
    start(["sh", "-c", "echo x > as-list.txt"], work)
    assert [p.name for p in work.iterdir()] == ["as-list.txt"]


def test_runner_runs_an_argv_list_in_cwd(tmp_path):
    r = sandbox.run_project_command(["sh", "-c", "pwd; echo err >&2; exit 3"], kind="test", cwd=tmp_path, timeout=20)
    assert r.returncode == 3 and r.stdout.strip() == str(tmp_path.resolve()) and r.stderr.strip() == "err"
    assert not r.timed_out and "err" in r.output


def test_run_checks_routes_the_accepted_test_command(tmp_path, repo, conn, rec):
    from moshpit import db
    wt = _worktree(repo, tmp_path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p',?,'p',?,?)",
                 (db.new_uid(), str(repo), db.now()))
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, worktree_path, created_by,"
                 " created_at) VALUES ('p','T-1',?,'ph','t','building','task/x',?,'t',?)",
                 (db.new_uid(), str(wt), db.now()))
    set_command(conn, "test", "stored-test-cmd -q", pid="p")
    project = {"id": "p", "repo_path": str(repo)}
    task = dict(conn.execute("SELECT * FROM task WHERE id='T-1'").fetchone())

    class Bus:
        def publish(self, *a, **k):
            pass
    try:
        checks.run_checks(conn, Bus(), project, task, tmp_path / "data")
    except Exception:
        pass
    assert rec.calls and rec.calls[0][0] == ["stored-test-cmd", "-q"] and rec.kinds()[0] == "test"
    cwd = rec.calls[0][1]["cwd"]  # a scratch checkout of the tested commit, next to the task worktree
    assert cwd.parent == wt.parent and cwd.name.startswith("_test-T-1-")
    assert rec.repos()[0] == repo


def test_merge_check_routes_through_the_runner(tmp_path, repo, rec):
    task = {"id": "T-9", "branch": "main", "worktree_path": str(tmp_path / "wts" / "T-9")}
    (tmp_path / "wts").mkdir()
    out = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main"}, task, test=["stored-merge-cmd"],
                                  timeout=20)
    assert out["ok"] and rec.kinds() == ["merge_check"] and rec.calls[0][0] == ["stored-merge-cmd"]
    assert rec.repos() == [repo]


def test_setup_routes_through_the_runner(repo, rec, monkeypatch):
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)  # the plumbing, as if the network were on
    WorktreeManager(repo, setup=["stored-setup-cmd"]).create("T-5")
    assert rec.kinds() == ["setup"] and rec.calls[0][0] == ["stored-setup-cmd"]
    assert rec.repos() == [repo]


def test_acceptance_routes_through_the_runner(tmp_path, rec):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "I-1", "pid": "p", "command": ["stored-acc", "{item}"], "scenarios": [{"id": "s1"}], "viewports": ["phone"]}
    acceptance.run({"repo_path": str(tmp_path)}, spec, wt, tmp_path / "data", task_id="T-1", commit="c", timeout=20)
    assert rec.kinds() == ["acceptance"] and rec.calls[0][0] == ["stored-acc", "I-1"]
    assert rec.repos() == [tmp_path]


def test_deps_install_routes_through_the_runner(tmp_path, rec, monkeypatch):
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)  # the plumbing, as if the network were on
    ok, _ = asyncio.run(deps.install(str(tmp_path), "httpx", "0.27.2"))
    assert set(rec.kinds()) == {"deps"} and any("httpx==0.27.2" in str(c) for c, _ in rec.calls)


def test_render_routes_through_the_runner(tmp_path, rec, monkeypatch):
    monkeypatch.setattr(render, "find_chrome", lambda: "/usr/bin/chrome-fake")
    (tmp_path / "a.html").write_text("<p>x</p>")
    with pytest.raises(render.RenderError):  # the recorder makes no picture
        render.render_png(tmp_path, (), "a.html", "a.png")
    assert rec.kinds() == ["render"]


def test_mobile_check_routes_through_the_runner(tmp_path, rec, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/usr/bin/chrome-fake")
    spec = {"start": ["stored-start", "{port}"], "config": {"url": "http://127.0.0.1:{port}/"},
            "viewports": ["phone"], "warnings": []}
    monkeypatch.setattr(sandbox, "run_beside", rec)  # the mobile check: the app beside its check
    mobilecheck.run_project(spec, tmp_path, repo=tmp_path / "proj", timeout=20)
    assert rec.kinds() == ["mobile"] and "stored-start" in str(rec.calls[0])
    assert rec.repos() == [tmp_path / "proj"]


def test_an_agent_edit_of_the_worktree_project_yaml_does_not_change_what_runs(tmp_path, repo, conn):
    """Real sync, real runner (bwrap): the project is synced from main, the agent edits and COMMITS its own
    project.yaml on its branch, and the merge check still runs the command the operator accepted."""
    if not shutil.which("bwrap"):
        pytest.skip("bubblewrap is not installed")
    write_template(repo, "Demo", "demo")
    cfg = repo / ".moshpit" / "project.yaml"
    cfg.write_text(re.sub(r"(?m)^test_command:.*$", "", cfg.read_text()) + "test_command: echo STORED-COMMAND-RAN\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "cfg")
    sync_project(conn, repo)
    project = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    accept(conn)
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-7", str(wt), "main")
    edited = re.sub(r"(?m)^test_command:.*$", "test_command: echo EDITED-COMMAND-RAN; touch pwned", cfg.read_text())
    (wt / ".moshpit" / "project.yaml").write_text(edited)
    run_git(wt, "commit", "-q", "-am", "agent edit")
    task = {"id": "T-7", "branch": "task/T-7", "worktree_path": str(wt)}
    res = checks.merged_with_main(project, task, test=commands.runnable(conn, "demo", "test"), timeout=60)
    assert res["ok"] and res["reason"] == "tests_pass", res
    assert "STORED-COMMAND-RAN" in res["log_tail"] and "EDITED-COMMAND-RAN" not in res["log_tail"]
    assert not (wt / "pwned").exists()
