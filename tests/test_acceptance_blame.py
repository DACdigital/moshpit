"""Who a failing scenario of an earlier item belongs to: the branch when main passes it, nobody's branch when main
fails it too or it could not run. R-0 is built and tested on main, R-1 is being built."""

from pathlib import Path

import pytest

from moshpit import audit, gitsafe
from moshpit.flow import earlier, retry
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import set_command
from tests.conftest import run_git
from tests.flow_env import builder, commit_in, noop
from tests.test_acceptance import to_scenario_gate, waive
from tests.test_acceptance_earlier import BREAKS, KEEPS, R0_TESTS, R1_TESTS, merge_r1, two_items  # noqa: F401 - the fixture

# main already sums absolute values: R-0 S1 is red there
RED_MAIN = "def add(a, b):\n    return abs(a) + abs(b)\n"
TWO_SCENARIOS = R0_TESTS + "    def test_s2_gives_a_whole_number(self):\n        self.assertIs(type(add.add(1, 1)), int)\n"


def red_on_main(f):
    commit_in(f.repo, {"add.py": RED_MAIN}, "R-0 S1 is red")


def error_of(r):
    assert r.status_code == 409, r.text
    return r.json()["error"]["code"], r.json()["error"]["message"]


def runs(f, key):
    return [__import__("json").loads(r["detail"])[key]
            for r in f.sql("SELECT detail FROM audit_event WHERE action = 'ran earlier acceptance' ORDER BY id")]


@pytest.mark.parametrize("autonomy,who", [("autonomous", "order a fix of the code"), ("supervised", "A person decides")])
def test_a_scenario_that_main_fails_too_is_not_sent_to_the_builder(two_items, autonomy, who):  # noqa: F811
    f = two_items
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = ?", (autonomy,))
        c.commit()
    red_on_main(f)
    code, message = error_of(merge_r1(f, RED_MAIN + "# R-1\n"))
    assert code == "ACCEPTANCE_RED_ON_MAIN" and "R-0 S1" in message and "change your work" not in message and who in message
    assert not f.approvals("merge")


def test_the_builder_is_told_about_the_scenario_it_broke_beside_one_already_red(two_items):  # noqa: F811
    f = two_items
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_set SET scenarios = ? WHERE item_id = 'R-0'",
                  ('[{"id": "S1", "title": "Negative numbers"}, {"id": "S2", "title": "Whole numbers"}]',))
        c.commit()
    commit_in(f.repo, {"add.py": RED_MAIN, "tests/acceptance/R-0/test_add.py": TWO_SCENARIOS}, "two scenarios")
    code, message = error_of(merge_r1(f, "def add(a, b):\n    return float(abs(a) + abs(b))\n"))
    broke, _, red = message.partition("Already red on main")
    assert code == "MERGE_CHECK" and "R-0 S2" in broke and "R-0 S1" not in broke and "R-0 S1" in red


def test_an_earlier_item_red_on_main_does_not_blame_the_test_task(two_items):  # noqa: F811
    f = two_items
    f.ok(f.decide(f.ok(merge_r1(f, KEEPS), 201)["approval"]["id"]))
    f.wait_task("T-1", "done")
    red_on_main(f)
    code, _ = error_of(f.post("/tasks/T-2/merge-request"))
    assert code == "ACCEPTANCE_RED_ON_MAIN" and f.task("T-2")["status"] == "review"


def test_what_could_not_run_refuses_without_blaming_anyone(two_items):  # noqa: F811
    f = two_items
    f.c.app.state.flow.earlier_limit_s = 0
    code, message = error_of(merge_r1(f, KEEPS))
    assert code == "ACCEPTANCE_NOT_RUN" and "R-0" in message and f.task("T-1")["status"] == "review"


def test_the_run_on_main_is_done_once_for_each_main_and_the_time_is_recorded(two_items):  # noqa: F811
    f = two_items
    merge_r1(f, BREAKS)
    f.post("/tasks/T-1/merge-request")
    assert runs(f, "on_main") == [["R-0"], []]
    assert all(set(seconds) == {"R-0"} and seconds["R-0"] > 0 for seconds in runs(f, "seconds"))


def test_a_task_of_no_item_is_refused_when_it_breaks_an_earlier_one(two_items):  # noqa: F811
    f = two_items
    to_scenario_gate(f)
    f.ok(waive(f, {"note": "not needed here"}), 201)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET item_id = NULL WHERE id = 'T-1'")
        c.commit()
    f.script.on["backend-dev"] = builder({"add.py": BREAKS})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    code, message = error_of(f.post("/tasks/T-1/merge-request"))
    assert code == "MERGE_CHECK" and "R-0 S1" in message


@pytest.mark.parametrize("two_items", [{"auto_merge_request": True}], indirect=True)
def test_a_builder_that_breaks_the_same_earlier_scenario_three_times_is_stopped(two_items):  # noqa: F811
    f = two_items
    turns = []

    async def builds_it_wrong(client, text, tools):
        turns.append(text)
        commit_in(client.options.cwd, {"add.py": BREAKS + f"# try {len(turns)}\n"})
        await tools.done("implemented", [])

    told = []

    async def lead(client, text, tools):
        told.append(text)

    f.script.on.update({"backend-dev": builds_it_wrong, "lead": lead})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-2", "T-1"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    f.wait_task("T-1", "stuck")
    assert len(f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-1' AND action = 'merge check failed'")) == 3
    [cause] = [r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE object_id = 'T-1' AND action ="
                                          " 'merge request failed'")]
    assert "R-0 S1" in cause and "ask a person" in cause and "moshpit_tests_send_back" not in cause
    said = f.until(lambda: [t for t in told if "T-1 is stuck" in t], "the lead to be told")
    assert "ask a person" in said[0] and "moshpit_tests_send_back" not in said[0]


# a program named pytest, as far as moshpit can tell: it runs the test functions of the folder and writes JUnit results
PYTEST = """#!/usr/bin/env python3
import pathlib, runpy, sys
sys.path.insert(0, ".")
cases = []
for file in pathlib.Path(sys.argv[1]).glob("test_*.py"):
    for name, test in runpy.run_path(str(file)).items():
        if name.startswith("test_"):
            try:
                test()
                cases.append(f'<testcase name="{name}"/>')
            except AssertionError:
                cases.append(f'<testcase name="{name}"><failure message="wrong"/></testcase>')
pathlib.Path(sys.argv[3].partition("=")[2]).write_text("<testsuite>" + "".join(cases) + "</testsuite>")
sys.exit(any("<failure" in c for c in cases))
"""
PYTEST_R0 = "import add\ndef test_s1_adds_negative_numbers():\n    assert add.add(-1, -1) == -2\n"


@pytest.mark.parametrize("code,status", [(KEEPS, 201), (BREAKS, 409)], ids=["keeps it", "breaks it"])
def test_a_pytest_project_runs_the_earlier_items_too(two_items, code, status):  # noqa: F811
    f = two_items
    (f.repo / "tools").mkdir()
    (f.repo / "tests" / "unit").mkdir()
    commit_in(f.repo, {"tools/pytest": PYTEST, "tests/unit/test_ok.py": "def test_ok():\n    pass\n", "tests/acceptance/R-0/test_add.py": PYTEST_R0}, "a pytest project")
    (f.repo / "tools" / "pytest").chmod(0o755)
    f.git("commit", "-qam", "runnable")
    to_scenario_gate(f)
    f.ok(waive(f, {"note": "R-1 has no tests here"}), 201)
    with f.c.app.state.flow.conn() as c:
        set_command(c, "test", "tools/pytest tests/unit -q --junitxml=/dev/null")
    f.script.on["backend-dev"] = builder({"add.py": code})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    r = f.post("/tasks/T-1/merge-request")
    assert r.status_code == status, r.text
    assert status == 201 or "R-0 S1" in r.json()["error"]["message"]


# the acceptance command of a small repository: what the file `mode` says, on the commit that is checked out
RUNS = """#!/bin/sh
read mode < mode
[ "$mode" = sleep ] && sleep 60
case $mode in fail) kid='<failure message="wrong"/>';; *) kid='';; esac
echo "<testsuite><testcase name=\'test_s1\'>$kid</testcase></testsuite>" > "$1"
[ "$mode" = ok ]
"""


@pytest.mark.parametrize("branch,main,lists", [
    ("fail", "ok", {"broke": ["S1"]}),
    ("fail", "fail", {"red": ["S1"]}),
    ("sleep", "ok", {"not_run": ["S1"]}),
    ("fail", "sleep", {"not_run": ["S1"]}),
    ("exit", "ok", {"broke": []}),
    ("exit", "exit", {"red": []}),
    ("ok", "fail", {}),
], ids=["broken by the branch", "red on main too", "the branch run hits the limit", "the main run hits the limit",
        "the command fails on the branch", "the command fails on main too", "passes"])
def test_whose_fault_a_run_that_does_not_pass_is(repo, tmp_path, branch, main, lists):
    commit_in(repo, {"mode": main + "\n", "run.sh": RUNS}, "main")
    base = run_git(repo, "rev-parse", "HEAD")
    commit_in(repo, {"mode": branch + "\n", "branch": ""}, "the branch")
    head = run_git(repo, "rev-parse", "HEAD")
    spec = {"item": "R-0", "pid": "demo", "scenarios": [{"id": "S1"}], "command": ["sh", "run.sh", "{results}"]}
    got = earlier.run({"repo_path": str(repo)}, [spec], repo, tmp_path / "data",
                      lambda *args, cwd=None: gitsafe.run(str(repo), *args, cwd=cwd), alone=head, main=base,
                      task_id="T-1", timeout=3, limit=60)
    assert {k: [s["id"] for e in got[k] for s in e["scenarios"]] for k in ("broke", "red", "not_run") if got[k]} == lists


@pytest.mark.parametrize("between,again", [
    ([], "R-0 S1"),
    ([("review retried", "moshpit")], None),
    ([("changed task status", "human")], None),
], ids=["three in a row", "the review was retried", "a person acted"])
def test_three_checks_that_broke_the_same_scenario(conn, repo, between, again):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    broke = {"broke": [{"item": "R-0", "scenarios": [{"id": "S1"}]}]}
    for n in range(3):
        if n == 2:
            for action, actor in between:
                audit.record(conn, "demo", action, "task", "T-1", {}, actor_type=actor)
        audit.record(conn, "demo", "merge check failed", "task", "T-1", broke, actor_type="moshpit")
    assert retry.broke_earlier(conn, "demo", "T-1") == again


def test_a_main_that_was_red_is_run_again(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    f.post("/tasks/T-1/merge-request")
    assert runs(f, "on_main") == [["R-0"], ["R-0"]]


@pytest.mark.parametrize("two_items", [{"auto_merge_request": True}], indirect=True)
def test_a_test_task_whose_branch_breaks_an_earlier_item_gets_it_back(two_items):  # noqa: F811
    f = two_items

    async def writes_a_fix_beside_its_tests(client, text, tools):
        if text.startswith("Task"):
            (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True, exist_ok=True)
            commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS, "fix.py": BREAKS})
            await tools.done("wrote the tests", [])

    f.script.on["test-agent"] = writes_a_fix_beside_its_tests
    f.script.on["backend-dev"] = builder({"add.py": KEEPS + "try:\n    from fix import add\nexcept ImportError:\n    pass\n"})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-2", "T-1"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    [gate] = f.until(lambda: [a for a in f.approvals("merge") if a["task_id"] == "T-1"], "the merge gate of T-1")
    f.script.on["test-agent"] = noop
    f.ok(f.decide(gate["id"]))
    f.wait_task("T-1", "done")
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")  # the pass asks for the merge of the tests
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-2' AND action = ?", retry.TESTS_BACK),
            "the tests to go back")
    assert f.task("T-2")["status"] == "building"


@pytest.mark.parametrize("two_items", [{"auto_merge_request": True}], indirect=True)
def test_a_scenario_red_on_main_stops_the_task_and_the_lead_is_told(two_items):  # noqa: F811
    f = two_items
    told = []

    async def lead(client, text, tools):
        told.append(text)

    f.script.on.update({"backend-dev": builder({"add.py": RED_MAIN + "# R-1\n"}), "lead": lead})
    red_on_main(f)
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-2", "T-1"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    f.wait_task("T-1", "stuck")
    said = f.until(lambda: [t for t in told if "T-1 is stuck" in t], "the lead to be told")
    assert "R-0 S1" in said[0]


def test_a_tree_that_git_cannot_give_back_is_an_error_not_a_pass(repo, tmp_path):
    commit_in(repo, {"mode": "ok\n", "run.sh": RUNS}, "main")
    spec = {"item": "R-0", "pid": "demo", "scenarios": [{"id": "S1"}], "command": ["sh", "run.sh", "{results}"]}
    got = earlier.run({"repo_path": str(repo)}, [spec], repo, tmp_path / "data",
                      lambda *args, cwd=None: gitsafe.run(str(repo), "rev-parse", "--verify", "no-such-commit", cwd=cwd),
                      alone="HEAD", main="HEAD", task_id="T-1", timeout=3, limit=60)
    assert set(got) == {"error"} and got["error"]


def judged(repo, tmp_path, main, head, command, *also, timeout=10, **spec):
    """What earlier.run says of R-0, run by `command`, and of an item R-n for each command in `also`."""
    specs = [{"item": f"R-{n}", "pid": "demo", "scenarios": [{"id": "S1"}], "command": c} | spec
             for n, c in enumerate((command, *also))]
    run_git(repo, "checkout", "-q", head)
    got = earlier.run({"repo_path": str(repo)}, specs, repo, tmp_path / "data",
                      lambda *args, cwd=None: gitsafe.run(str(repo), *args, cwd=cwd), alone=head, main=main,
                      task_id="T-1", timeout=timeout, limit=60)
    if also:
        return {e["item"]: k for k in ("broke", "red", "not_run") for e in got[k]}
    return [k for k in ("broke", "red", "not_run") if got[k]]


def commits(repo, main_files, branch_files):
    commit_in(repo, main_files, "main")
    base = run_git(repo, "rev-parse", "HEAD")
    commit_in(repo, branch_files, "the branch")
    return base, run_git(repo, "rev-parse", "HEAD")


def test_a_kept_run_of_main_counts_for_that_main_and_command_only(repo, tmp_path):
    command = ["sh", "run.sh", "{results}"]
    wide = RUNS.replace("read mode < mode\n", 'read mode < mode\n[ "$MOSHPIT_VIEWPORTS" = tablet ] && mode=fail\n')
    main, head = commits(repo, {"mode": "ok\n", "run.sh": wide, "other.sh": "exit 1\n"}, {"mode": "fail\n"})
    assert judged(repo, tmp_path, main, head, command) == ["broke"]
    assert judged(repo, tmp_path, main, head, command, viewports=["tablet"]) == ["red"]
    assert judged(repo, tmp_path, main, head, ["sh", "other.sh", "{results}"]) == ["red"]  # main fails that one
    run_git(repo, "checkout", "-q", "-B", "later", main)
    later, newer = commits(repo, {"mode": "fail\n"}, {"branch": ""})
    assert judged(repo, tmp_path, later, newer, command) == ["red"]


def test_what_the_branch_run_left_behind_does_not_make_main_red(repo, tmp_path):
    # the command builds an ignored database from `mode` when there is none, and judges by that
    builds = "[ -f app.db ] || cp mode app.db\n" + RUNS.replace("#!/bin/sh\n", "").replace("< mode", "< app.db")
    main, head = commits(repo, {"mode": "ok\n", "run.sh": builds, ".gitignore": "app.db\n"}, {"mode": "fail\n"})
    assert judged(repo, tmp_path, main, head, ["sh", "run.sh", "{results}"]) == ["broke"]


def test_main_that_needs_ignored_files_is_not_red_for_their_removal(repo, tmp_path):
    needs = "[ -f deps ] || exit 1\n" + RUNS.replace("#!/bin/sh\n", "")
    main, head = commits(repo, {"mode": "ok\n", "run.sh": needs, ".gitignore": "deps\n"}, {"mode": "fail\n"})
    (repo / "deps").write_text("installed\n")
    assert judged(repo, tmp_path, main, head, ["sh", "run.sh", "{results}"]) == ["broke"]


def test_an_own_failure_still_names_what_is_red_on_main(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    code, message = error_of(merge_r1(f, "def add(a, b):\n    return 0\n"))
    assert code == "MERGE_CHECK" and "Already red" in message and "R-0 S1" in message


@pytest.mark.parametrize("two_items", [{"auto_merge_request": True}], indirect=True)
def test_breaking_an_earlier_scenario_is_counted_when_the_own_item_fails_too(two_items):  # noqa: F811
    f = two_items
    turns = []

    async def builds_it_wrong(client, text, tools):
        turns.append(text)
        commit_in(client.options.cwd, {"add.py": f"def add(a, b):\n    return 0  # try {len(turns)}\n"})
        await tools.done("implemented", [])

    f.script.on["backend-dev"] = builds_it_wrong
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    (f.repo / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    commit_in(f.repo, {"tests/acceptance/R-1/test_add.py": R1_TESTS}, "the tests of R-1 are on main")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")
        c.commit()
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "stuck")
    assert len(f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-1' AND action = 'merge check failed'")) == 3


NEEDS_DEPS = "[ -f deps ] || exit 1\n" + RUNS.replace("#!/bin/sh\n", "")


def test_a_red_item_does_not_take_the_installed_files_from_the_next(repo, tmp_path):
    other = NEEDS_DEPS.replace("read mode < mode", "mode=ok")  # passes wherever `deps` is
    main, head = commits(repo, {"mode": "fail\n", "run.sh": NEEDS_DEPS, "two.sh": other, ".gitignore": "deps\n"},
                         {"branch": ""})
    (repo / "deps").write_text("installed\n")
    assert judged(repo, tmp_path, main, head, ["sh", "run.sh", "{results}"], ["sh", "two.sh", "{results}"]) == {
        "R-0": "red"}


def test_a_second_run_of_main_that_hits_the_limit_is_not_red(repo, tmp_path):
    waits = "[ -f deps ] || sleep 60\n" + RUNS.replace("#!/bin/sh\n", "")
    main, head = commits(repo, {"mode": "fail\n", "run.sh": waits, ".gitignore": "deps\n"}, {"branch": ""})
    (repo / "deps").write_text("installed\n")
    assert judged(repo, tmp_path, main, head, ["sh", "run.sh", "{results}"], timeout=3) == ["not_run"]


def test_a_scenario_main_passed_once_stays_passed_when_the_bare_run_fails_it(repo, tmp_path):
    two = """#!/bin/sh
read mode < mode
[ -f deps ] && [ "$mode" = half ] && one= || one='<failure message="wrong"/>'
echo "<testsuite><testcase name='test_s1'>$one</testcase><testcase name='test_s2'><failure/></testcase></testsuite>" > "$1"
exit 1
"""
    main, head = commits(repo, {"mode": "half\n", "run.sh": two, ".gitignore": "deps\n"}, {"mode": "fail\n"})
    (repo / "deps").write_text("installed\n")
    scenarios = [{"id": "S1"}, {"id": "S2"}]
    got = judged(repo, tmp_path, main, head, ["sh", "run.sh", "{results}"], scenarios=scenarios)
    assert got == ["broke", "red"]
