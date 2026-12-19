"""Every site that runs project code goes through moshpit.sandbox.run_project_command, with the command from
moshpit's stored project config, never from the worktree's project.yaml."""

import asyncio

import pytest

from moshpit import sandbox
from moshpit.flow import acceptance, checks, deps, mobilecheck, render
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git


class Recorder:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.result = sandbox.RunResult(returncode, stdout, stderr)

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return self.result

    def kinds(self):
        return [kw["kind"] for _, kw in self.calls]


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(sandbox, "run_project_command", r)
    return r


def _worktree(repo, tmp_path):
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/x", str(wt), "main")
    return wt


def test_runner_runs_a_shell_string_in_cwd(tmp_path):
    r = sandbox.run_project_command("pwd; echo err >&2; exit 3", kind="test", cwd=tmp_path, timeout=20)
    assert r.returncode == 3 and r.stdout.strip() == str(tmp_path.resolve()) and r.stderr.strip() == "err"
    assert not r.timed_out and "err" in r.output


def test_run_checks_routes_the_stored_test_command(tmp_path, repo, conn, rec):
    from moshpit import db
    wt = _worktree(repo, tmp_path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p',?,'p',?,?)",
                 (db.new_uid(), str(repo), db.now()))
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, worktree_path, created_by,"
                 " created_at) VALUES ('p','T-1',?,'ph','t','building','task/x',?,'t',?)",
                 (db.new_uid(), str(wt), db.now()))
    conn.commit()
    project = {"id": "p", "test_command": "stored-test-cmd"}
    task = dict(conn.execute("SELECT * FROM task WHERE id='T-1'").fetchone())

    class Bus:
        def publish(self, *a, **k):
            pass
    try:
        checks.run_checks(conn, Bus(), project, task, tmp_path / "data")
    except Exception:
        pass
    assert rec.calls and rec.calls[0][0] == "stored-test-cmd" and rec.kinds()[0] == "test"
    assert rec.calls[0][1]["cwd"] == str(wt) or str(rec.calls[0][1]["cwd"]) == str(wt)


def test_merge_check_routes_through_the_runner(tmp_path, repo, rec):
    task = {"id": "T-9", "branch": "main", "worktree_path": str(tmp_path / "wts" / "T-9")}
    (tmp_path / "wts").mkdir()
    out = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main", "test_command": "stored-merge-cmd"},
                                  task, timeout=20)
    assert out["ok"] and rec.kinds() == ["merge_check"] and rec.calls[0][0] == "stored-merge-cmd"


def test_setup_routes_through_the_runner(repo, rec):
    WorktreeManager(repo, setup_command="stored-setup-cmd").create("T-5")
    assert rec.kinds() == ["setup"] and rec.calls[0][0] == "stored-setup-cmd"


def test_acceptance_routes_through_the_runner(tmp_path, rec):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "I-1", "pid": "p", "command": "stored-acc {item}", "scenarios": [{"id": "s1"}], "viewports": ["phone"]}
    acceptance.run({"repo_path": str(tmp_path)}, spec, wt, tmp_path / "data", task_id="T-1", commit="c", timeout=20)
    assert rec.kinds() == ["acceptance"] and "stored-acc" in rec.calls[0][0]


def test_deps_install_routes_through_the_runner(tmp_path, rec):
    ok, _ = asyncio.run(deps.install(str(tmp_path), "httpx", "0.27.2"))
    assert set(rec.kinds()) == {"deps"} and any("httpx==0.27.2" in str(c) for c, _ in rec.calls)


def test_render_routes_through_the_runner(tmp_path, rec, monkeypatch):
    monkeypatch.setattr(render, "find_chrome", lambda: "/usr/bin/chrome-fake")
    html = tmp_path / "a.html"
    html.write_text("<p>x</p>")
    with pytest.raises(render.RenderError):  # the recorder makes no picture
        render.render_png(html, tmp_path / "a.png")
    assert rec.kinds() == ["render"]


def test_mobile_check_routes_through_the_runner(tmp_path, rec, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/usr/bin/chrome-fake")
    spec = {"config": {"start_command": "stored-start {port}", "url": "http://127.0.0.1:{port}/"},
            "viewports": ["phone"], "warnings": []}
    mobilecheck.run_project(spec, tmp_path, timeout=20)
    assert rec.kinds() == ["mobile"] and "stored-start" in str(rec.calls[0])


def test_an_agent_edit_of_the_worktree_project_yaml_does_not_change_what_runs(tmp_path, repo, rec):
    """The agent rewrites setup_command and test_command in its worktree: the stored commands still run."""
    (repo / ".moshpit").mkdir(exist_ok=True)
    (repo / ".moshpit" / "project.yaml").write_text("test_command: committed-test\nsetup_command: committed-setup\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "cfg")
    wt = WorktreeManager(repo, setup_command="committed-setup").create("T-7").path
    (wt / ".moshpit" / "project.yaml").write_text("test_command: touch pwned\nsetup_command: touch pwned\n")
    task = {"id": "T-7", "branch": "task/T-7", "worktree_path": str(wt)}
    checks.merged_with_main({"repo_path": str(repo), "main_branch": "main", "test_command": "committed-test"},
                            task, timeout=20)
    cmds = [c for c, _ in rec.calls]
    assert cmds == ["committed-setup", "committed-test"]
    assert not (wt / "pwned").exists()
    assert acceptance.settings({"repo_path": str(repo)})["command"] == acceptance.DEFAULT_COMMAND
