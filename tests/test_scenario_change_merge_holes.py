"""What may reach main with a wanted change, and what a failed or repeated merge leaves behind."""

import os
import sqlite3
from pathlib import Path

import pytest

from moshpit.flow import scenario_change
from moshpit.gates.errors import GateError
from tests.flow_env import commit_in
from tests.scenario_change_env import f, order  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_scenario_change_merge import (
    FOLDER,
    HELPER,
    NEW_TESTS,
    ZERO,
    change,
    merge,
    on_main,
    request,
    second_scenario,
    writes,
)

KEPT = {f"{FOLDER}/test_add.py": NEW_TESTS}


def refused(f, r, *words):
    assert r.status_code == 409 and all(w in r.text for w in words), r.text
    assert not f.approvals("merge")


def test_the_merge_commit_itself_holds_the_new_tests(f):
    writes(f, KEPT)
    change(f)
    merge(f)
    [row] = f.sql("SELECT json_extract(detail, '$.commit') AS sha FROM audit_event WHERE action = 'merged task' AND"
                  " object_id = 'T-1'")
    assert row["sha"] == f.git("rev-parse", "main")  # the commit that is pushed
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()


def link(tree):
    os.symlink("/etc/passwd", tree / FOLDER / "data")


def key(tree):
    (tree / FOLDER / "keys.py").write_text(f"KEY = '{'AKIA' + 'Q7RN2XWBMT5KDH3P'}'\n")


def build_output(tree):
    (tree / FOLDER / "__pycache__").mkdir()
    (tree / FOLDER / "__pycache__" / "x.pyc").write_bytes(b"\0\1")


def attributes(tree):
    (tree / FOLDER / ".gitattributes").write_text("* -diff\n")


def dependencies(tree):
    (tree / FOLDER / "requirements.txt").write_text("requests\n")


@pytest.mark.parametrize("bad,said", [(link, "data"), (key, "credential"), (build_output, "x.pyc"),
                                      (attributes, ".gitattributes"),
                                      (dependencies, "requirements.txt")],
                         ids=["link", "key", "build output", "attributes", "dependencies"])
def test_the_new_tests_are_scanned_before_they_reach_main(f, bad, said):
    async def fn(client, text, tools):
        tree = Path(client.options.cwd)
        (tree / FOLDER / "test_add.py").write_text(NEW_TESTS)
        if not os.path.lexists(tree / FOLDER / "data"):
            bad(tree)
        f.git("-C", str(tree), "add", "-f", "-A", FOLDER)
        f.git("-C", str(tree), "commit", "-q", "-m", "the new tests")
        await tools.done("changed the tests", [])

    f.script.on["test-agent"] = fn
    before = f.git("rev-parse", "main")
    change(f)
    r = request(f)
    refused(f, r, said)
    assert f.git("rev-parse", "main") == before


def test_a_merge_that_could_not_be_saved_can_be_asked_again(f):
    writes(f, KEPT)
    change(f)
    gate = f.ok(request(f), 201)["approval"]
    with f.c.app.state.flow.conn() as c:  # the database fails right after git merged
        c.execute("CREATE TRIGGER boom BEFORE UPDATE ON scenario_change WHEN NEW.status = 'merged' BEGIN SELECT"
                  " RAISE(ABORT, 'boom'); END")
        c.commit()
    with pytest.raises(sqlite3.IntegrityError):
        f.decide(gate["id"])
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()  # git has merged
    with f.c.app.state.flow.conn() as c:
        c.execute("DROP TRIGGER boom")
        c.commit()
    assert f.git("status", "--porcelain", "--untracked-files=no") == ""
    merged = f.git("rev-parse", "main")
    f.ok(f.post("/tasks/T-1/merge"))
    f.wait_task("T-1", "done")
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "merged"
    assert f.git("rev-parse", "main") == merged  # nothing is merged a second time


def test_a_named_failure_excuses_no_other_test(f):
    commit_in(f.repo, {f"{FOLDER}/test_helper.py": HELPER}, "R-0 has a helper test")
    writes(f, KEPT, remove=[f"{FOLDER}/test_helper.py"])
    change(f)  # S1 is named and fails on its old test; the helper fails too and is nobody's scenario
    refused(f, request(f), "R-0")


def test_newer_tests_on_main_are_not_lost(f):
    writes(f, KEPT)
    change(f)
    commit_in(f.repo, {f"{FOLDER}/test_more.py": "# added on main since\n"}, "R-0 gets another file")
    refused(f, request(f), "merge main")
    assert on_main(f, f"{FOLDER}/test_more.py")


def test_the_approval_names_what_changes_beyond_the_order(f):
    second_scenario(f)
    passing = ZERO.replace("), 0)", "), 4)")  # S2 as the built code does it
    commit_in(f.repo, {f"{FOLDER}/test_zero.py": passing, f"{FOLDER}/notes.txt": "old\n"}, "R-0 as it is now")
    weaker = passing.replace("self.assertEqual(add.add(2, -2), 4)", "self.assertTrue(True)")
    writes(f, KEPT | {f"{FOLDER}/test_zero.py": weaker}, remove=[f"{FOLDER}/notes.txt"])
    change(f)
    [shown] = f.ok(request(f), 201)["approval"]["payload"]["scenario_changes"]
    assert shown["files"] == [f"removed {FOLDER}/notes.txt", f"changed {FOLDER}/test_add.py",
                              f"changed {FOLDER}/test_zero.py"]
    assert shown["others"] == [f"{FOLDER}/test_zero.py: T.test_s2_opposites (changed)"]


def test_a_failing_new_test_names_the_test_task(f):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS.replace(", 2)", ", 3)")})
    change(f)
    r = request(f)
    assert r.status_code == 409 and "test task T-2 writes it" in r.text, r.text


def test_a_conflict_that_came_after_the_gate_never_reaches_main(f):
    writes(f, KEPT)
    change(f)
    gate = f.ok(request(f), 201)["approval"]
    commit_in(f.repo, {"add.py": "def add(a, b):\n    return 0\n"}, "add.py changes on main")
    f.decide(gate["id"])
    f.wait_task("T-1", "stuck")
    assert "<<<<<<<" not in f.git("show", "main:add.py")
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "approved"


@pytest.mark.parametrize("by_hand", [(), ("tests",), ("scenarios",)],
                         ids=["the code only", "the code and the tests", "the code and the scenario file"])
def test_a_merge_by_hand_is_not_taken_for_the_whole_change(f, by_hand):
    writes(f, KEPT)
    change(f)
    gate = f.ok(request(f), 201)["approval"]
    f.git("-c", "user.name=p", "-c", "user.email=p@localhost", "merge", "-q", "--no-ff", "-m", "by hand", "task/T-1")
    if "tests" in by_hand:
        commit_in(f.repo, KEPT, "the tests, by hand")  # the scenario file is still the old one
    if "scenarios" in by_hand:  # and here the tests are still the old ones
        with f.c.app.state.flow.conn() as c:
            project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
            files = scenario_change.scenario_files(c, project, gate["payload"]["scenario_changes"])
        commit_in(f.repo, files, "the scenario file, by hand")
    f.decide(gate["id"])
    f.wait_task("T-1", "done")
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()
    assert "their product" in on_main(f, ".moshpit/scenarios/R-0.md")


@pytest.mark.parametrize("extra,newer,said", [
    ({f"{FOLDER}/requirements.txt": "requests\n"}, {}, "cannot go to main"),
    ({}, {f"{FOLDER}/test_more.py": "# added on main since\n"}, "merge main into its branch"),
], ids=["a file that may not go", "newer files on main"])
def test_what_the_test_task_must_repair_is_sent_to_the_test_task(f, extra, newer, said):
    writes(f, KEPT | extra)
    if newer:  # main moves while the test task writes the change, after it took main (the script merges it)
        write = f.script.on["test-agent"]

        async def then_main_moves(client, text, tools):
            await write(client, text, tools)  # it takes main first
            if "wanted change" in text and not os.path.exists(f.repo / FOLDER / "test_more.py"):
                commit_in(f.repo, newer, "R-0 gets another file")

        f.script.on["test-agent"] = then_main_moves
    f.c.app.state.flow.auto_merge_request = True  # as in a real project: nobody asks for the merge by hand
    order(f, by="person")
    f.until(lambda: [t for r, t in f.script.calls if r == "test-agent" and said in t], "told")
    assert not [t for r, t in f.script.calls if r != "test-agent" and said in t]


def test_tests_of_the_same_name_in_two_classes_are_both_listed(f):
    second_scenario(f)
    passing = ZERO.replace("), 0)", "), 4)")
    twice = passing + passing.split("import add\n")[1].replace("class T(", "class U(")
    commit_in(f.repo, {f"{FOLDER}/test_zero.py": twice}, "R-0 as it is now")
    writes(f, KEPT | {f"{FOLDER}/test_zero.py": twice.replace("self.assertEqual(add.add(2, -2), 4)", "pass", 1)})
    change(f)
    [shown] = f.ok(request(f), 201)["approval"]["payload"]["scenario_changes"]
    assert shown["others"] == [f"{FOLDER}/test_zero.py: T.test_s2_opposites (changed)"]


def test_a_git_step_that_fails_stops_the_building_of_the_merge_commit(f):
    with pytest.raises(GateError) as e:  # never a commit of what happens to be there
        scenario_change.build(str(f.repo), "0" * 40, ["main"], [], {}, "x")
    assert e.value.code == "GIT_FAILED"
