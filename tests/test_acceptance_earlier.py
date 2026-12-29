"""The merge check also runs the acceptance tests of the items that are already on main. A unittest project: item R-0 is
built and tested on main, R-1 is being built."""

import os
from pathlib import Path

import pytest

from moshpit.flow import acceptance, checks, hygiene, service
from tests.command_store import set_command
from tests.conftest import run_git
from tests.flow_env import builder, commit_in
from tests.test_acceptance import S1, S2, to_scenario_gate, waive
from tests.test_policy_settings import UI

# R-0 S1 holds for a real sum only; R-1's scenarios (1+2 and 0+0) also hold for a sum of absolute values
R0_TESTS = """import unittest
import add
class T(unittest.TestCase):
    def test_s1_adds_negative_numbers(self):
        self.assertEqual(add.add(-1, -1), -2)
"""
R1_TESTS = """import unittest
import add
class T(unittest.TestCase):
    def test_s1_adds(self):
        self.assertEqual(add.add(1, 2), 3)
    def test_s2_adds_zeros(self):
        self.assertEqual(add.add(0, 0), 0)
"""
R0_SCENARIO = ('[{"id": "S1", "title": "Negative numbers", "covers": [1], "given": "two negative numbers",'
               ' "when": "add is called", "then": "it returns their sum"}]')
KEEPS = "def add(a, b):\n    return a + b  # R-1\n"
BREAKS = "def add(a, b):\n    return abs(a) + abs(b)\n"
BREAKS_BOTH = "def add(a, b):\n    return 7\n"
# the same file name as R-0's test, with nothing left to fail
LOOSENED = R0_TESTS.replace("-2)", "add.add(-1, -1))")
# breaks R-0 on its own; a fix.py from elsewhere (a sibling task, the test branch) would hide that
NEEDS_A_FIX = BREAKS + "try:\n    from fix import add\nexcept ImportError:\n    pass\n"


# the code is right with the test branch, and only with it
async def writes_r1_tests_and_repairs_add(client, text, tools):
    if text.startswith("Task"):
        (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True)
        commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS, "fix.py": "def add(a, b):\n    return a + b\n"})
        await tools.done("wrote the tests", [])


# what the project tests (the builder's code) can do to the scratch tree before the earlier items run
def project_test(body):
    return f"""import os, pathlib, unittest
class T(unittest.TestCase):
    def test_ok(self):
        {body}
"""


R0_WANTS_NO = R0_TESTS.replace("import add\n", "import add, pathlib\nassert not pathlib.Path({!r}).exists()\n")


async def approves_all_files(client, text, tools):
    """Approves; a file outside the task's own folder needs its own finding."""
    named = [f for f in ("add.py", "fix.py", "other.py", "tests/acceptance/R-0/test_add.py") if f in text]
    await tools.review_report("approve", "ok", [{"severity": "nit", "file": f, "text": "read"} for f in named])


async def writes_r1_tests_and_loosens_r0(client, text, tools):
    if text.startswith("Task"):
        (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True)
        commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS,
                                       "tests/acceptance/R-0/test_add.py": LOOSENED})
        await tools.done("wrote the tests", [])


async def writes_r1_tests(client, text, tools):
    if text.startswith("Task"):
        (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True)
        commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS})
        await tools.done("wrote the tests", [])


@pytest.fixture
def two_items(build_api, repo, request):
    client, f = build_api(acceptance=True, **getattr(request, "param", {}))
    with client:
        (repo / "tests" / "acceptance" / "R-0").mkdir(parents=True)
        commit_in(repo, {"test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
                         "add.py": "def add(a, b):\n    return a + b\n",
                         "tests/acceptance/R-0/test_add.py": R0_TESTS}, "R-0 is built")

        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        f.script.on.update({"po-agent": po, "reviewer": approves_all_files, "test-agent": writes_r1_tests})
        with f.c.app.state.flow.conn() as c:
            set_command(c, "test", "python3 -m unittest")
            c.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, test_task_id, updated_at)"
                      " VALUES ('demo', 'R-0', 'approved', ?, 'T-91', 'now')", (R0_SCENARIO,))
            for tid, role in (("T-90", "backend-dev"), ("T-91", "test-agent")):
                c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                          " created_by, created_at) VALUES ('demo', ?, ?, 'R-0', 'build', 'Old', ?, 'done', ?, 'po', 'now')",
                          (tid, tid, role, f"task/{tid}"))
            c.commit()
        yield f


def merge_r1(f, code):
    """R-1 built as `code` and its tests reviewed; returns the answer to the merge request of its code task."""
    f.script.on["backend-dev"] = builder({"add.py": code})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    return f.post("/tasks/T-1/merge-request")


def test_a_later_item_that_breaks_an_earlier_one_is_refused_and_told_which(two_items):
    f = two_items
    r = merge_r1(f, BREAKS)
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK", r.text
    for words in ("R-0", "S1", "Negative numbers", "-2", "tests/acceptance/R-0/", "must not change"):
        assert words in err["message"]
    assert not f.approvals("merge")
    # a run of an unmerged branch is not R-0's own result
    assert not (Path(f.c.app.state.runs.data_dir) / "evidence" / "demo" / "R-0").exists()


def test_a_later_item_that_keeps_the_earlier_one_green_gets_its_gate(two_items):
    f = two_items
    f.ok(merge_r1(f, KEEPS), 201)
    assert (Path(f.c.app.state.runs.data_dir) / "earlier" / "demo" / "R-0" / "S1").is_dir()  # it did run


def test_an_item_whose_own_tests_fail_too_is_told_both(two_items):
    message = merge_r1(two_items, BREAKS_BOTH).json()["error"]["message"]
    for words in ("S1: ", "S2: ", "R-0 S1", "Negative numbers"):
        assert words in message


def test_a_test_task_that_loosens_an_earlier_test_changes_nothing(two_items):
    f = two_items
    f.script.on["test-agent"] = writes_r1_tests_and_loosens_r0
    r = merge_r1(f, BREAKS)
    assert r.status_code == 409 and "R-0 S1" in r.json()["error"]["message"], r.text


def test_a_test_task_cannot_merge_a_change_to_another_items_tests(two_items):
    f = two_items
    f.script.on["test-agent"] = writes_r1_tests_and_loosens_r0
    f.ok(f.decide(f.ok(merge_r1(f, KEEPS), 201)["approval"]["id"]))
    f.wait_task("T-1", "done")
    r = f.post("/tasks/T-2/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_HYGIENE", r.text
    assert "tests/acceptance/R-0/test_add.py" in err["message"] and "tests/acceptance/R-1/" not in err["message"]


@pytest.mark.parametrize("body", [
    f'pathlib.Path("tests/acceptance/R-0/test_add.py").write_text({LOOSENED!r})',
    f'pathlib.Path("add.py").write_text({KEEPS!r})',
], ids=["rewrite the earlier test", "rewrite the code"])
def test_project_tests_cannot_make_an_earlier_item_pass(two_items, body):
    f = two_items
    commit_in(f.repo, {"test_ok.py": project_test(body)}, "a test that writes")
    r = merge_r1(f, BREAKS)
    assert r.status_code == 409 and "R-0 S1" in r.json()["error"]["message"], r.text


def test_an_items_tests_on_main_run_for_its_own_tasks_when_its_run_is_not_due(two_items):
    f = two_items
    task = {"id": "T-92", "item_id": "R-0", "role_id": "backend-dev"}
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        main = f.git("rev-parse", "HEAD")
        assert [s["item"] for s in acceptance.earlier_items(c, project, task, main)] == ["R-0"]
        assert acceptance.earlier_items(c, project, task, main, {"item": "R-0"}) == []


def test_code_that_only_the_test_branch_repairs_does_not_pass_for_the_earlier_item(two_items):
    f = two_items
    f.script.on["test-agent"] = writes_r1_tests_and_repairs_add
    r = merge_r1(f, NEEDS_A_FIX)
    assert r.status_code == 409 and "R-0 S1" in r.json()["error"]["message"], r.text


@pytest.mark.parametrize("left", ["conftest.py", "tests/left.log"], ids=["a new file", "an ignored file in tests"])
def test_a_file_the_project_tests_leave_is_gone_before_an_earlier_item_runs(two_items, left):
    f = two_items
    commit_in(f.repo, {".gitignore": ".worktrees/\n__pycache__/\n*.log\n",
                       "test_ok.py": project_test(f'pathlib.Path({left!r}).write_text("")'),
                       "tests/acceptance/R-0/test_add.py": R0_WANTS_NO.format(left)}, "a test that leaves a file")
    f.ok(merge_r1(f, KEEPS), 201)
    assert (Path(f.c.app.state.runs.data_dir) / "earlier" / "demo" / "R-0" / "S1").is_dir()


@pytest.mark.parametrize("left", ["left", "tests/left"], ids=["in the tree", "ignored, in tests"])
def test_a_folder_with_its_own_git_dir_left_in_the_tree_is_gone_too(two_items, left):
    f = two_items
    body = f'os.system("git init -q {left}"); pathlib.Path("{left}/x").write_text("")'
    commit_in(f.repo, {".gitignore": ".worktrees/\n__pycache__/\ntests/left/\n", "test_ok.py": project_test(body),
                       "tests/acceptance/R-0/test_add.py": R0_WANTS_NO.format(left)},
              "a test that leaves a repository")
    f.ok(merge_r1(f, KEEPS), 201)
    assert (Path(f.c.app.state.runs.data_dir) / "earlier" / "demo" / "R-0" / "S1").is_dir()  # it did run


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_scratch_tree_that_cannot_be_cleaned_is_a_failed_check_not_a_pass(two_items):
    f = two_items
    body = ('os.makedirs("tests/stuck/in", exist_ok=True); pathlib.Path("tests/stuck/in/x").write_text(""); '
            'os.chmod("tests/stuck/in", 0o500)')
    commit_in(f.repo, {"test_ok.py": project_test(body)}, "a test that locks a folder")
    r = merge_r1(f, KEEPS)
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_CHECK_ERROR", r.text
    assert not f.approvals("merge")


@pytest.mark.parametrize("change,listed", [
    ([], ["R-0"]),
    (["UPDATE scenario_set SET status = 'waived'"], []),
    (["UPDATE task SET status = 'ready' WHERE id = 'T-90'"], []),
    (["UPDATE scenario_set SET item_id = 'R-7'", "UPDATE task SET item_id = 'R-7'",
      "UPDATE task SET status = 'review' WHERE id = 'T-91'"], []),
    (["UPDATE scenario_set SET scenarios = '[]'"], []),
], ids=["on main", "waived", "no merged code", "no tests on main", "no scenarios"])
def test_which_items_the_check_of_another_task_runs(two_items, change, listed):
    f = two_items
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        for statement in change:
            c.execute(statement)
        got = acceptance.earlier_items(c, project, {"id": "T-92", "role_id": "backend-dev"}, f.git("rev-parse", "HEAD"))
        other = acceptance.earlier_items(c, project, {"id": "T-93", "role_id": "po-agent"}, "HEAD")
        c.rollback()
    assert [s["item"] for s in got] == listed and other == []


@pytest.mark.parametrize("own,blocked", [("", True), ("tests/acceptance/R-1/", False)], ids=["no item", "its item"])
def test_a_test_agent_changes_only_the_tests_of_its_item(repo, own, blocked):
    base = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "-qb", "task/T-2")
    (repo / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    commit_in(repo, {"tests/acceptance/R-1/test_add.py": R1_TESTS})
    found = hygiene.scan(str(repo), base, "task/T-2", own_tests=own)["blockers"]
    assert any("tests/acceptance/R-1/test_add.py" in b for b in found) is blocked


@pytest.mark.parametrize("role,off,folder", [("test-agent", "", "tests/acceptance/R-1/"), ("backend-dev", "", None),
                                             ("test-agent", "acceptance: false\n", None)],
                         ids=["test-agent", "a builder", "acceptance off"])
def test_the_folder_a_task_is_held_to(tmp_path, role, off, folder):
    (tmp_path / ".moshpit").mkdir()
    (tmp_path / ".moshpit" / "project.yaml").write_text("name: Demo\n" + off)
    assert acceptance.own_tests({"repo_path": str(tmp_path)}, {"role_id": role, "item_id": "R-1"}) == folder


def test_tests_that_are_gone_from_main_refuse_the_merge_and_say_so(two_items):
    f = two_items
    f.git("rm", "-rq", "tests/acceptance/R-0")
    f.git("commit", "-qm", "the tests are gone")
    r = merge_r1(f, KEEPS)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCEPTANCE_MISSING", r.text
    assert "tests/acceptance/R-0/" in r.json()["error"]["message"]


def test_the_note_about_unmerged_tests_is_not_put_on_an_earlier_items_failure():
    m = {"reason": "earlier_fail", "broke": [{"item": "R-0", "scenarios": []}]}
    message = service.merge_check_message(m, "main", {"task": "T-2"})
    assert "R-0" in message and "task T-2" not in message


@pytest.mark.parametrize("two_items", [{"auto_merge_request": True}], indirect=True)
def test_a_task_of_no_item_waits_for_a_command_the_earlier_items_need(two_items):
    f = two_items
    to_scenario_gate(f)  # plans T-1
    f.ok(waive(f, {"note": "not needed here"}), 201)  # no card of its own for R-1
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "python3 check.py")  # neither pytest nor unittest: nothing can run R-0's tests
        c.execute("UPDATE task SET item_id = NULL WHERE id = 'T-1'")
        c.commit()
    commit_in(f.repo, {"check.py": "print('ok')\n"}, "a check")
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-1' AND action = 'auto merge request waits'"
                          " AND detail LIKE '%NO_ACCEPTANCE_COMMAND%'"), "the merge request to wait")
    assert f.task("T-1")["status"] == "review"
    card = f.get("/next").json()["action"]
    assert card["kind"] == "setup" and "acceptance_command" in card["detail"]
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text().replace("test_command: python3 check.py", "test_command: python3 -m unittest"))
    f.git("commit", "-qam", "unittest")
    f.ok(f.post("/sync"))
    f.until(lambda: len(f.sql("SELECT 1 FROM audit_event WHERE action = 'auto merge request waits'")) == 2
            and not f.c.app.state.flow.background, "the sync's asking to end")
    [offer] = [p for p in f.ok(f.get("/commands", headers=UI))["proposals"] if p["name"] == "test"]
    f.ok(f.post("/commands/adopt", {"name": "test", "sha256": offer["sha256"]}, headers=UI))
    f.until(lambda: [a for a in f.approvals("merge") if a["task_id"] == "T-1"], "the merge gate of T-1")


def test_the_home_card_asks_for_a_command_once_a_task_needs_the_earlier_items(two_items):
    f = two_items
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "make test")
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert acceptance.command_wait(c, project) is None  # R-0 is done and no task is in review
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-90' OR id = 'T-91'")
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-90'")
        assert "make test" in (acceptance.command_wait(c, project) or "")
        c.rollback()


def test_an_older_earlier_test_brought_back_through_a_second_merge_base_is_refused(two_items, monkeypatch):
    f = two_items
    strict = (f.repo / "tests" / "acceptance" / "R-0" / "test_add.py").read_text()
    test = "tests/acceptance/R-0/test_add.py"
    commit_in(f.repo, {test: LOOSENED}, "the old, weak test")
    f.git("checkout", "-qb", "sibling")
    f.git("checkout", "-q", "main")
    commit_in(f.repo, {test: strict}, "the test as it is now")
    f.git("checkout", "-q", "sibling")
    with monkeypatch.context() as m:  # newer than main's commit: git then compares with this merge base
        m.setenv("GIT_COMMITTER_DATE", "2099-01-01T00:00:00")
        commit_in(f.repo, {"other.py": ""}, "sibling work")
    f.git("checkout", "-q", "main")

    async def brings_it_back(client, text, tools):
        if text.startswith("Task"):
            run_git(client.options.cwd, "merge", "-q", "--no-edit", "sibling")
            commit_in(client.options.cwd, {test: LOOSENED, "add.py": BREAKS})
            await tools.done("implemented", [])

    f.script.on["backend-dev"] = brings_it_back
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    f.git("merge", "-q", "--no-ff", "--no-edit", "sibling")
    r = f.post("/tasks/T-1/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_HYGIENE", r.text
    assert test in r.json()["error"]["message"] and not f.approvals("merge")


@pytest.mark.parametrize("change", ["scenarios = '[]'", "test_task_id = NULL"], ids=["no scenarios", "no test task"])
def test_an_item_that_has_no_tests_to_run_asks_for_no_command(two_items, change):
    f = two_items
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "make test")
        c.execute(f"UPDATE scenario_set SET {change}")
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-91'")
        assert acceptance.command_wait(c, dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())) is None
        c.rollback()


def test_a_merge_check_whose_own_scenarios_pass_says_so_and_names_them(repo, tmp_path):
    script = 'echo "<testsuite><testcase name=\'test_s1\'/></testsuite>" > "$1"\n'
    (repo / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    commit_in(repo, {"run.sh": script, "tests/acceptance/R-1/test_it.py": ""}, "a runner and the item's tests")
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(tmp_path / "wt"), "main")
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}], "extra": [], "tests": None,
            "command": ["sh", "run.sh", "{results}"]}
    task = {"id": "T-1", "branch": "task/T-1", "worktree_path": str(tmp_path / "wt")}
    res = checks.merged_with_main({"id": "demo", "repo_path": str(repo), "main_branch": "main"}, task, test=["true"], acceptance_spec=spec,
                                  data_dir=tmp_path / "data", timeout=60)
    assert res["ok"] and res["reason"] == "acceptance_pass", res
    assert [s["outcome"] for s in res["scenarios"]] == ["pass"]
