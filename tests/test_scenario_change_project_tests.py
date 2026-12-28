"""The project's own test command collects the acceptance tests too. With a wanted change of an earlier scenario the
project tests must neither send the builder round in circles nor run the outdated test."""

from itertools import count

import pytest

from moshpit import audit, db
from moshpit.flow import checks
from tests.command_store import set_command
from tests.flow_env import commit_in
from tests.test_acceptance_earlier import BREAKS, R0_TESTS, two_items  # noqa: F401 - the fixture
from tests.test_scenario_change import order
from tests.test_acceptance import to_scenario_gate

PROJECT_TESTS = "python3 -m unittest discover -s tests/acceptance/R-0"  # as a plain pytest run would include them
NEW_TESTS = R0_TESTS.replace("-2)", "2)")  # what the changed scenario asks for
HINT = "moshpit_scenario_change"


def builds(code):
    """A builder that commits something new every time it is asked."""
    turn = count()

    async def fn(client, text, tools):
        if text.startswith("Task") or "tests failed" in text:
            commit_in(client.options.cwd, {"add.py": code + f"# {next(turn)}\n"})
            await tools.done("implemented", [])
    return fn


@pytest.fixture
def f(two_items):  # noqa: F811
    f = two_items
    f.c.app.state.flow.scenario_changes = True
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", PROJECT_TESTS)
        c.commit()
    f.script.on["backend-dev"] = builds(BREAKS)
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    return f


def start(f):
    f.ok(f.post("/tasks/T-1/assign"), 201)


def new_tests(f, change="SC-1", *, reviewed=True):
    """The test task of a change, its new tests on its branch and, with `reviewed`, approved by a review. moshpit makes
    such a task itself from the next part on."""
    f.git("checkout", "-q", "-b", "task/T-50", "main")
    commit_in(f.repo, {"tests/acceptance/R-0/test_add.py": NEW_TESTS}, "new tests of R-0")
    head = f.git("rev-parse", "HEAD")
    f.git("checkout", "-q", "main")
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-50', 'T-50', 'R-0', 'build', 'New tests', 'test-agent', 'review',"
                  " 'task/T-50', 'moshpit', 'now')")
        c.execute("UPDATE task SET worktree_path = ? WHERE id = 'T-50'", (str(f.repo),))
        c.execute("UPDATE scenario_change SET test_task = 'T-50' WHERE id = ?", (change,))
        if reviewed:
            run = "reviewed-T-50"
            for action, detail in (("started review", {"run": run, "commit": head}),
                                   ("reported review", {"run": run, "verdict": "approve"})):
                audit.record(c, "demo", action, "task", "T-50", detail, actor_type="moshpit", actor_id="moshpit")
            c.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                      " VALUES ('demo', ?, 'T-50', ?, 'approve', 'ok', '[]', ?)", (db.new_uid(), run, db.now()))
        c.commit()


def results(f, tid="T-1"):
    return [r["outcome"] for r in f.sql("SELECT outcome FROM test_result WHERE task_id = ? AND kind = 'tests'", tid)]


def builder_texts(f):
    return [text for role, text in f.script.calls if role == "backend-dev"]


def test_without_a_change_the_builder_and_lead_are_told_how_to_ask_for_one(f):
    start(f)
    f.wait_task("T-1", "stuck")
    sent = [t for t in builder_texts(f) if "tests failed" in t]
    assert HINT in sent[0] and "tests/acceptance/R-0/" in sent[0] and "T-1" in sent[0]
    with f.c.app.state.flow.conn() as c:
        assert checks.failed_runs(c, "demo", "T-1") > 1
    order(f, by="person")
    with f.c.app.state.flow.conn() as c:
        assert checks.failed_runs(c, "demo", "T-1") == 0  # the count starts again


def test_while_the_feature_is_off_nothing_is_offered(f):
    f.c.app.state.flow.scenario_changes = False
    start(f)
    f.wait_task("T-1", "stuck")
    assert not any(HINT in t for t in builder_texts(f))


@pytest.mark.parametrize("state", ["a person has not answered", "no test task", "tests not reviewed"])
def test_the_code_task_waits_for_the_reviewed_tests(f, state):
    order(f, by="lead" if state == "a person has not answered" else "person")
    if state == "tests not reviewed":
        new_tests(f, reviewed=False)
    start(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'checks wait for new tests'"), "the wait")
    assert f.task("T-1")["status"] == "review" and results(f) == []
    assert not any("tests failed" in t for t in builder_texts(f))


def test_the_project_tests_run_with_the_new_tests(f):
    order(f, by="person")
    new_tests(f)
    start(f)
    f.until(lambda: results(f), "the project tests")
    assert results(f) == ["pass"]
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    f.ok(f.post("/tasks/T-2/assign"), 201)  # the tests of the code's own item, which every merge waits for
    f.wait_task("T-2", "review")
    f.until(lambda: f.get("/tasks/T-2/checks").json()["reviews"], "review of T-2")
    r = f.post("/tasks/T-1/merge-request")
    # the project tests passed on the merged tree; the old tests of R-0 still run by themselves, and refuse
    assert r.status_code == 409 and "R-0" in r.text and "tests fail when the branch is merged" not in r.text, r.text


def test_the_test_task_of_a_change_does_not_run_the_project_tests(f):
    order(f, by="person")
    new_tests(f)
    out = f.c.portal.call(f.c.app.state.flow.run_checks, "demo", "T-50")
    assert out == {"passed": True, "results": [], "next": None}
    assert results(f, "T-50") == []


def test_a_rejected_change_holds_nothing_back(f):
    out = order(f)
    f.ok(f.decide(out["approval_id"], "reject", reason="no"))
    start(f)
    f.wait_task("T-1", "stuck")
    assert results(f)[0] == "fail"
