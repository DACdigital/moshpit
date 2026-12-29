"""Setup, test, eval and the merge check run only commands the operator accepted, and say in plain words what waits."""

import contextlib
import inspect
import json
from pathlib import Path

import pytest

from moshpit import commands, db, sandbox
from moshpit.flow import checks
from tests.command_store import accept, clear, set_command
from tests.flow_env import GOOD_ADD, PLAN, builder, make_api, run_git

WAITS = "from the repository is not accepted yet. Accept it under 'Commands to review' on the project home page"
SETUP_WAITS = "waiting for you to accept the setup command"
EVAL_PLAN = {"milestones": [{"id": "M1", "name": "Core", "items": [{"id": "R-1", "title": "Add", "spec": "1. add works.",
             "tasks": [{"title": "Add", "owns": ["add.py"], "role": "agentic-engineer"}]}]}]}


@pytest.fixture
def f(build_api):
    client, flow = build_api(auto_review=False)
    with client:
        yield flow


@contextlib.contextmanager
def store(f):
    with f.c.app.state.flow.conn() as c:
        yield c
        c.commit()


def offer(f, name, line, source=".moshpit/project.yaml"):
    """The repository has this command and the operator has not accepted it."""
    with store(f) as c:
        clear(c, name)
        try:
            commands.offer(line)
        except commands.CommandError as e:
            commands.note_repo(c, "demo", name, line, source, None, e)
        else:
            commands.note_repo(c, "demo", name, line, source, None)
            commands.propose(c, "demo", name, line, source, None, "from the repository")


def ready(f, plan=PLAN):
    tid = f.plan_and_approve_specs(plan)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    return tid


def built(f, plan=PLAN, role="backend-dev"):
    f.script.on[role] = builder({"add.py": GOOD_ADD})
    tid = ready(f, plan)
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "review")
    return tid


def error(r):
    assert r.status_code == 409, r.text
    return r.json()["error"]["code"], r.json()["error"]["message"]


# checks -------------------------------------------------------------------------------------------------------------

def test_an_unaccepted_test_command_never_runs_and_the_checks_say_where_to_accept_it(f):
    tid = built(f)
    offer(f, "test", "touch ran")
    code, message = error(f.post(f"/tasks/{tid}/checks/run"))
    assert (code, message) == ("COMMAND_NOT_ACCEPTED", f"The test command {WAITS}.")
    assert f.sql("SELECT * FROM test_result") == []
    with store(f) as c:
        accept(c)
    assert f.ok(f.post(f"/tasks/{tid}/checks/run"))["passed"]
    assert [r["command"] for r in f.sql("SELECT command FROM test_result")] == ["touch ran"]


def test_an_unaccepted_eval_stops_the_checks_before_the_tests(f):
    tid = built(f, EVAL_PLAN, "agentic-engineer")
    offer(f, "eval:agentic-engineer", "touch ran")
    code, message = error(f.post(f"/tasks/{tid}/checks/run"))
    assert (code, message) == ("COMMAND_NOT_ACCEPTED", f"The eval command of the role agentic-engineer {WAITS}.")
    assert f.sql("SELECT * FROM test_result") == []


def test_a_text_that_cannot_be_a_command_is_not_taken_for_no_command(f):
    tid = built(f, EVAL_PLAN, "agentic-engineer")
    offer(f, "eval:agentic-engineer", "run {nope}", ".moshpit/roles/agentic-engineer.md")
    code, message = error(f.post(f"/tasks/{tid}/checks/run"))
    assert code == "COMMAND_NOT_ACCEPTED"
    assert message == ("The eval command of the role agentic-engineer from the repository cannot be used: unknown "
                       "placeholder {nope}. Change it in .moshpit/roles/agentic-engineer.md, then accept it under "
                       "'Commands to review' on the project home page.")


def test_a_newer_proposal_does_not_stop_the_accepted_command(f):
    tid = built(f)
    project_yaml = f.repo / ".moshpit" / "project.yaml"
    project_yaml.write_text(project_yaml.read_text().replace("python3 check.py", "touch newer"))
    f.ok(f.post("/sync"))
    with store(f) as c:
        assert [p["text"] for p in commands.pending(c, "demo")] == ["touch newer"]
    assert f.ok(f.post(f"/tasks/{tid}/checks/run"))["passed"]
    assert [r["command"] for r in f.sql("SELECT command FROM test_result")] == ["python3 check.py"]


def test_an_accepted_command_with_a_placeholder_is_refused_with_the_reason(f):
    tid = built(f)
    with store(f) as c:
        set_command(c, "test", "serve {port}")
    code, message = error(f.post(f"/tasks/{tid}/checks/run"))
    assert code == "COMMAND_UNUSABLE" and message.startswith("The test command cannot run: no value for {port}. Change it")


# merge --------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,said", [("test", "The test command"),
                                       ("eval:agentic-engineer", "The eval command of the role agentic-engineer")])
def test_a_merge_waits_for_a_command_that_is_not_accepted(f, name, said):
    """The results are from before: a merge check without the test command would pass on nothing."""
    tid = built(f, EVAL_PLAN, "agentic-engineer")
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    offer(f, name, "false")
    code, message = error(f.post(f"/tasks/{tid}/merge-request"))
    assert code == "CHECKS_REQUIRED" and f"{said} {WAITS}" in message
    assert f.approvals("merge") == []


EVAL = "eval:agentic-engineer"
OTHER = "result is from another command; run it again"
STALE = [  # (the command that changed after the checks passed, its new line or None for removed, what the refusal says)
    pytest.param("test", "true", f"the tests {OTHER}", id="another test"),
    pytest.param("test", None, "the project has no test_command", id="test removed"),
    pytest.param(EVAL, "false", f"the eval {OTHER}", id="another eval")]


def checked(f):
    """A task whose test and eval passed."""
    tid = built(f, EVAL_PLAN, "agentic-engineer")
    with store(f) as c:
        set_command(c, EVAL, "true")
    assert f.ok(f.post(f"/tasks/{tid}/checks/run"))["passed"]
    return tid


def change(f, name, line):
    with store(f) as c:
        clear(c, name) if line is None else set_command(c, name, line)


@pytest.mark.parametrize("name,line,said", STALE)
def test_results_of_another_command_open_no_merge_gate(f, name, line, said):
    tid = checked(f)
    change(f, name, line)
    code, message = error(f.post(f"/tasks/{tid}/merge-request"))
    assert code == "CHECKS_REQUIRED" and said in message
    assert f.approvals("merge") == []


@pytest.mark.parametrize("name,line,said", STALE)
def test_an_open_merge_gate_does_not_merge_on_results_of_another_command(f, name, line, said):
    tid = checked(f)
    f.ok(f.post(f"/tasks/{tid}/merge-request"))
    change(f, name, line)
    out = f.ok(f.decide(f.approvals("merge")[0]["id"]))["effects"]["merge"]
    assert (out["outcome"], out["code"]) == ("failed", "CHECKS_REQUIRED") and said in out["message"]
    assert f.task(tid)["status"] == "review"


def test_a_refused_merge_goes_through_once_the_checks_ran_again(f):
    tid = checked(f)
    f.ok(f.post(f"/tasks/{tid}/merge-request"))
    change(f, "test", "true")
    assert f.ok(f.decide(f.approvals("merge")[0]["id"]))["effects"]["merge"]["outcome"] == "failed"
    assert f.ok(f.post(f"/tasks/{tid}/checks/run"))["passed"]
    f.ok(f.post(f"/tasks/{tid}/merge"))
    assert f.task(tid)["status"] == "done"


@pytest.mark.parametrize("accepted", [True, False])
def test_a_new_commit_gets_its_gate_only_with_accepted_commands(f, accepted):
    """The checks run on that commit first."""
    tid = checked(f)
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"))["approval"]
    run_git(f.task(tid)["worktree_path"], "commit", "-q", "--allow-empty", "-m", "late")
    if not accepted:
        offer(f, "test", "make other")
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["code"] == "BRANCH_MOVED"
    if accepted:
        new = f.until(lambda: f.approvals("merge"), "the gate of the new commit")[0]
        assert f.ok(f.decide(new["id"]))["effects"]["merge"]["outcome"] == "merged" and f.task(tid)["status"] == "done"
    else:
        f.wait_task(tid, "stuck")
        assert f"The test command {WAITS}" in f.get("/next").json()["action"]["detail"] and not f.approvals("merge")
    assert not f.sql("SELECT 1 FROM run r JOIN agent a ON a.id = r.agent_id WHERE a.role_id = 'reviewer'")  # reviews are off


@pytest.mark.parametrize("late,merged", [("def add(a, b):\n    return 0\n", False), (GOOD_ADD + "# late\n", True)],
                         ids=["checks failed", "checks passed"])
def test_a_new_commit_gets_its_gate_only_with_green_checks(f, late, merged):
    tid = checked(f)
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"))["approval"]
    told = []

    async def again(client, text, tools):
        told.append(text)

    f.script.on["agentic-engineer"] = again
    wt = Path(f.task(tid)["worktree_path"])
    (wt / "add.py").write_text(late)
    run_git(wt, "commit", "-qam", "late")
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["code"] == "BRANCH_MOVED"
    if merged:
        new = f.until(lambda: f.approvals("merge"), "the gate of the new commit")[0]
        assert f.ok(f.decide(new["id"]))["effects"]["merge"]["outcome"] == "merged" and f.task(tid)["status"] == "done"
    else:
        f.until(lambda: told, "the builder has it again")
        assert "tests failed" in told[0] and not f.approvals("merge") and f.task(tid)["status"] == "building"


def test_the_merge_check_cannot_be_called_without_saying_which_test_runs():
    assert inspect.signature(checks.merged_with_main).parameters["test"].default is inspect.Parameter.empty


def test_the_merge_check_runs_the_accepted_command(f):
    tid = built(f)
    with store(f) as c:  # passes on the branch alone, fails on the merge commit
        set_command(c, "test", "test ! -e later.txt")
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    (f.repo / "later.txt").write_text("x")
    run_git(f.repo, "add", "later.txt")
    run_git(f.repo, "commit", "-q", "-m", "main moved")
    code, message = error(f.post(f"/tasks/{tid}/merge-request"))
    assert code == "MERGE_CHECK" and "tests fail" in message


# the review step ------------------------------------------------------------------------------------------------------

def test_a_review_stuck_on_an_unaccepted_command_says_what_to_do_and_a_retry_refuses_until_then(build_api):
    client, f = build_api()
    with client:
        offer(f, "test", "python3 check.py")
        f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
        tid = ready(f)
        f.ok(f.post("/build/dispatch"))
        f.wait_task(tid, "stuck")
        detail = f.get("/next").json()["action"]["detail"]
        assert f"The test command {WAITS}. Then retry the review." in detail
        code, message = error(f.post(f"/tasks/{tid}/retry-review"))
        assert (code, message) == ("COMMAND_NOT_ACCEPTED", f"The test command {WAITS}.")
        with store(f) as c:
            accept(c)
        f.ok(f.post(f"/tasks/{tid}/retry-review"))
        f.until(lambda: f.sql("SELECT 1 FROM test_result WHERE outcome = 'pass'"), "the accepted command ran")


def test_the_build_card_says_to_accept_a_test_command_the_repository_already_has(f):
    offer(f, "test", "python3 check.py")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "setup" and card["detail"] == f"The test command {WAITS}."


# setup --------------------------------------------------------------------------------------------------------------

def test_a_task_waits_for_the_setup_command_and_is_not_a_failed_run(f):
    tid = ready(f)
    offer(f, "setup", "touch ran")
    out = f.ok(f.post("/build/dispatch"))
    assert out["started"] == [] and [(w["task_id"], w["code"]) for w in out["waiting"]] == [(tid, "COMMAND_NOT_ACCEPTED")]
    code, message = error(f.post(f"/tasks/{tid}/worktree"))
    assert (code, message) == ("COMMAND_NOT_ACCEPTED", f"The setup command {WAITS}.")
    task = f.task(tid)
    assert task["status"] == "ready" and task["worktree_path"] is None
    assert f.sql("SELECT 1 FROM run WHERE agent_id = 'A-05'") == []
    assert [w["reason"] for w in f.get("/build/dispatcher").json()["waiting"]] == [SETUP_WAITS]
    card = f.get("/next").json()["action"]
    assert card["kind"] == "accept_command" and SETUP_WAITS in card["title"]
    assert card["detail"] == f"The setup command {WAITS}."


def test_a_task_that_has_its_worktree_does_not_wait_for_setup(f):
    tid = built(f)
    offer(f, "setup", "touch ran")
    with store(f) as c:
        c.execute("UPDATE task SET status = 'ready' WHERE id = ?", (tid,))
    assert SETUP_WAITS not in [w["reason"] for w in f.get("/build/dispatcher").json()["waiting"]]
    assert f.get("/next").json()["action"]["kind"] != "accept_command"


def test_without_a_setup_command_the_task_starts(f):
    tid = ready(f)
    assert [s["task_id"] for s in f.ok(f.post("/build/dispatch"))["started"]] == [tid]


def _next(events):
    return None if events.empty() else events.get_nowait()


def test_accepting_the_setup_command_starts_the_waiting_task_at_once(build_api, monkeypatch):
    """The dispatcher hears of the operator's change: it has no tick in tests."""
    client, f = build_api(dispatch_auto=True)
    real, ran = sandbox.run_project_command, []

    def with_network(cmd, *, kind, **kw):  # as if the sandbox had a network for setup
        if kind != "setup":
            return real(cmd, kind=kind, **kw)
        ran.append(cmd)
        return sandbox.RunResult(0)

    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command", with_network)
    ui = {"origin": "http://127.0.0.1", "host": "127.0.0.1", "sec-fetch-site": "same-origin"}
    with client:
        offer(f, "setup", "make setup")
        tid = ready(f)
        f.until(lambda: SETUP_WAITS in [json.loads(r["detail"])["reason"] for r in f.sql(
            "SELECT detail FROM audit_event WHERE action = 'dispatch waits' AND object_id = ?", tid)], "the task waits")
        assert ran == []
        [p] = f.ok(f.get("/commands", headers=ui))["proposals"]
        events = f.c.portal.call(f.c.app.state.bus.subscribe)
        f.ok(f.post("/commands/adopt", {"name": "setup", "sha256": p["sha256"]}, headers=ui))
        heard = f.until(lambda: next((e for e in [_next(events)] if e and e["kind"] == "commands"), None), "the event")
        assert f.c.app.state.flow.dispatcher.wants(heard)  # any other event could wake it too
        f.until(lambda: f.task(tid)["status"] != "ready", "the task started")
        assert ran == [["make", "setup"]]


def test_everything_runs_on_a_database_without_the_old_columns(tmp_path, repo, monkeypatch):
    """The proof that no code path reads or writes them: they are gone, and the whole way to a merge gate works."""
    client, f = make_api(tmp_path, repo, monkeypatch, eval_command="python3 check.py", auto_review=False)
    conn = db.connect(tmp_path / "db" / "api.db")
    for table, column in (("project", "setup_command"), ("project", "test_command"), ("project", "sandbox_hosts"),
                          ("role", "eval_command")):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.commit()
    conn.close()
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        tid = built(f, EVAL_PLAN, "agentic-engineer")
        run = f.ok(f.post(f"/tasks/{tid}/checks/run"))
        assert [(r["kind"], r["outcome"]) for r in run["results"]] == [("tests", "pass"), ("eval", "pass")]
        assert f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["outcome"] == "pending"


def test_the_project_view_does_not_show_the_old_values(f):
    """They stay in an upgraded database, and would read as the commands that run."""
    with store(f) as c:
        c.execute("UPDATE project SET setup_command = 'stale-value', test_command = 'stale-value'")
        c.execute("UPDATE role SET eval_command = 'stale-value'")
    r = f.c.get("/v1/projects/demo")
    assert r.status_code == 200 and "stale-value" not in r.text and "test_command" not in r.json()


@pytest.mark.parametrize("line,title,said", [
    ("make setup", "1 ready task is waiting for you to accept the setup command", f"The setup command {WAITS}."),
    ("make {port}", "1 ready task cannot start: the setup command cannot run", "no value for {port}")])
def test_the_card_counts_only_the_tasks_that_need_setup_and_says_why_they_wait(f, line, title, said):
    first = ready(f)
    second = f.ok(f.post("/tasks", {"title": "two"}))["id"]
    with store(f) as c:
        c.execute("UPDATE task SET status = 'ready', role_id = 'backend-dev' WHERE id = ?", (second,))
    f.ok(f.post(f"/tasks/{first}/worktree"))
    if "{" in line:
        with store(f) as c:
            set_command(c, "setup", line)
    else:
        offer(f, "setup", line)
    card = f.get("/next").json()["action"]
    assert (card["kind"], card["title"], card["count"]) == ("accept_command", title, 1)
    assert said in card["detail"] and "1 other ready task can start now." in card["detail"]
    reasons = {r["task_id"]: r["reason"] for r in f.get("/build/dispatcher").json()["waiting"]}
    assert first not in reasons
    assert (SETUP_WAITS if "{" not in line else said) in reasons[second]
