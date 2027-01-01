"""A test file of the project, with no spec, can change together with the code that makes it wrong: ordered and
decided like a wanted change of a scenario, written by the item's test task, merged with the code."""

import asyncio
import threading
from pathlib import Path

import pytest

from moshpit import audit, notes, stops
from moshpit.flow import scenario_change, stall
from moshpit.gates import approvals, tasks
from moshpit.gates.errors import GateError
from tests.flow_env import builder, commit_in
from tests.scenario_change_env import QUOTE, UI, WHY, approve, code_of, question, set_autonomy
from tests.test_acceptance import to_scenario_gate
from tests.test_acceptance_earlier import R1_TESTS, two_items  # noqa: F401 - the fixture
from tests.waiting import hold_open

PROJECT = """import unittest
import add
class T(unittest.TestCase):
    def test_usage(self):
        self.assertEqual(add.usage(), "add a b")
    def test_sum(self):
        self.assertEqual(add.add(1, 1), 2)
"""
NEW_TESTS = PROJECT.replace('"add a b"', '"add A B"')
OLD_CODE = 'def add(a, b):\n    return a + b\ndef usage():\n    return "add a b"\n'
NEW_CODE = OLD_CODE.replace('"add a b"', '"add A B"')
OK_TESTS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
NAME = "test_usage.py"


def writes(f, files, remove=()):
    """The test-agent's script: R-1's acceptance tests at its first turn, and with it `files` (`remove` deleted)."""
    async def fn(client, text, tools):
        tree = Path(client.options.cwd)
        f.git("-C", str(tree), "merge", "--no-edit", "-q", "main")
        if not (tree / "tests" / "acceptance" / "R-1").exists():
            (tree / "tests" / "acceptance" / "R-1").mkdir(parents=True)
            commit_in(tree, {"tests/acceptance/R-1/test_add.py": R1_TESTS}, "tests of R-1")
        for name in remove:
            f.git("-C", str(tree), "rm", "-q", name)
        if files or remove:
            commit_in(tree, files, "the project test")
        await tools.done("wrote the tests", [])

    f.script.on["test-agent"] = fn


@pytest.fixture
def p(two_items):  # noqa: F811
    """R-1 is planned and its test task T-2 exists; its code task T-1 changes the usage line."""
    f = two_items
    commit_in(f.repo, {"add.py": OLD_CODE, NAME: PROJECT}, "the project's own test")
    f.script.on["backend-dev"] = builder({"add.py": NEW_CODE})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.c.app.state.flow.scenario_changes = True
    writes(f, {NAME: NEW_TESTS})
    return f


def order(f, files=(NAME,), *, by="person", source=None, quote=QUOTE, tid="T-1", item=None, scenarios=()):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        return flow.order_scenario_change(c, "demo", tid, item, list(scenarios), WHY, source, quote,
                                          agent_id="A-01" if by == "lead" else None, files=list(files))


def review_of_tests(f, n=1):
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE task_id = 'T-2' AND status = 'running'") == []
            and len(f.get("/tasks/T-2/checks").json()["reviews"]) >= n, "the review of the tests")
    f.wait_task("T-2", "review")


def build(f):
    """T-2 writes and is reviewed, then T-1 builds."""
    for tid in ("T-2", "T-1"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")


def request(f, tid="T-1"):
    return f.post(f"/tasks/{tid}/merge-request")


def merge(f, tid="T-1"):
    gate = next((a for a in f.approvals("merge") if a["task_id"] == tid), None) or f.ok(request(f, tid), 201)["approval"]
    f.ok(f.decide(gate["id"]))
    f.wait_task(tid, "done")
    return gate


def on_main(f, path):
    return f.git("show", f"main:{path}")


def test_the_changed_test_goes_to_main_with_the_code(p):
    f = p
    assert order(f)["status"] == "approved"
    build(f)
    gate = merge(f)
    assert on_main(f, NAME) == NEW_TESTS.strip() and "add A B" in on_main(f, "add.py")
    [change] = gate["payload"]["scenario_changes"]
    assert change["files"] == [f"changed {NAME}"] and change["others"] == [f"{NAME}: T.test_usage (changed)"]
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "merged"
    merge(f, "T-2")  # the test task follows the code, with the same file as main
    assert on_main(f, NAME) == NEW_TESTS.strip()


def test_the_writer_is_told_which_file_and_the_reviewer_is_asked(p):
    f = p
    order(f)
    assert NAME in f.task("T-2")["owns"]
    for words in (NAME, "only the lines", QUOTE, WHY):
        assert words in f.task("T-2")["description"]
    build(f)
    asked = [t for r, t in f.script.calls if r == "reviewer" and "nothing weaker" in t and NAME in t]
    assert asked and "verdict changes" in asked[0]


def test_only_the_named_file_goes_with_the_code(p):
    f = p
    writes(f, {NAME: NEW_TESTS, "test_ok.py": "# nothing left to fail\n"})

    async def approves(client, text, tools):  # even a reviewer that lets the other file pass
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": n, "text": "read"}
                                                    for n in ("add.py", "test_ok.py") if n in text])

    f.script.on["reviewer"] = approves
    order(f)
    build(f)
    merge(f)
    assert on_main(f, "test_ok.py") == OK_TESTS.strip()


def test_the_new_test_must_pass_on_the_merged_code(p):
    f = p
    writes(f, {NAME: PROJECT.replace('"add a b"', '"something else"')})
    order(f)
    f.ok(f.post("/tasks/T-2/assign"), 201)
    review_of_tests(f)
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.until(lambda: f.sql("SELECT 1 FROM test_result WHERE task_id = 'T-1' AND kind = 'tests' AND outcome = 'fail'"),
            "the code task's tests run with the new file")
    assert not f.approvals("merge") and on_main(f, NAME) == PROJECT.strip()


def test_a_deleted_named_file_is_not_merged(p):
    f = p
    writes(f, {}, remove=[NAME])
    order(f)
    build(f)
    r = request(f)
    assert r.status_code == 409 and "TESTS_REMOVED" in r.text, r.text
    assert on_main(f, NAME) == PROJECT.strip()


def test_the_writer_never_takes_a_named_file_to_main_itself(p):
    f = p
    order(f)
    build(f)
    merge(f)
    tree = Path(f.task("T-2")["worktree_path"])
    commit_in(tree, {NAME: NEW_TESTS.replace('self.assertEqual(add.usage(), "add A B")', "pass")}, "weaker")
    r = request(f, "T-2")
    assert r.status_code == 409 and "only with the code" in r.text, r.text


def test_a_withdrawn_change_does_not_reach_main_with_the_writer(p):
    f = p
    out = order(f)
    build(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'withdrawn' WHERE id = ?", (out["id"],))
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-1'")
        c.commit()
    r = request(f, "T-2")
    assert r.status_code == 409 and "only with the code" in r.text, r.text


def test_a_newer_main_version_of_the_file_is_not_undone(p):
    f = p
    order(f)
    build(f)
    commit_in(f.repo, {NAME: PROJECT + "# main moved\n"}, "main changes the file")
    r = request(f)
    assert r.status_code == 409 and "TESTS_BEHIND" in r.text, r.text


@pytest.mark.parametrize("name", [
    "add.py", "tests/acceptance/R-0/test_add.py", "conftest.py", "tests/conftest.py", "tests/__init__.py",
    "test_missing.py", "../test_usage.py", ".moshpit/tests/test_x.py", "tests", "tests/link.py", "tests/*.py",
    "tests/tox.ini", "tests/deep/conftest.py", "tests/deep/__init__.py",
])
def test_only_a_plain_test_file_of_the_project_can_be_named(p, name):
    f = p
    (f.repo / "tests" / "helpers.py").write_text("X = 1\n")
    (f.repo / "tests" / "conftest.py").write_text("")
    (f.repo / "tests" / "__init__.py").write_text("")
    (f.repo / "tests" / "link.py").symlink_to("../add.py")
    (f.repo / ".moshpit" / "tests").mkdir(parents=True, exist_ok=True)
    (f.repo / ".moshpit" / "tests" / "test_x.py").write_text("")
    (f.repo / "conftest.py").write_text("")
    (f.repo / "tests" / "deep").mkdir()
    for steers in ("tox.ini", "deep/conftest.py", "deep/__init__.py"):
        (f.repo / "tests" / steers).write_text("")
    f.git("add", "-A")
    f.git("add", "-f", ".moshpit/tests/test_x.py")
    f.git("commit", "-q", "-m", "files that may not be named")
    assert code_of(lambda: order(f, files=[name])) == "NOT_A_TEST_FILE"
    assert not f.sql("SELECT 1 FROM scenario_change")


def test_a_file_under_tests_can_be_named(p):
    f = p
    (f.repo / "tests" / "usage.txt").write_text("add a b\n")
    f.git("add", "-A")
    f.git("commit", "-q", "-m", "golden output")
    assert order(f, files=["tests/usage.txt"])["status"] == "approved"


@pytest.mark.parametrize("kwargs", [{"files": []}, {"item": "R-0"}, {"scenarios": [{"id": "S1", "removed": True}]}],
                         ids=["no file", "files and item", "files and scenarios"])
def test_an_order_names_files_or_scenarios(p, kwargs):
    assert code_of(lambda: order(p, **kwargs)) == "BAD_CHANGE"


def test_one_open_change_per_file(p):
    order(p)
    assert code_of(lambda: order(p)) == "CHANGE_OPEN"


def test_who_decides(p):
    f = p
    assert order(f, by="lead")["status"] == "proposed"  # supervised: a person
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'rejected'")
        c.commit()
    set_autonomy(f, "autonomous")
    assert order(f, by="lead")["status"] == "proposed"  # nobody's words ask for it
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'rejected'")
        c.commit()
    assert order(f, by="lead", source=question(f))["status"] == "approved"


def test_the_person_decides_on_the_gate(p):
    f = p
    out = order(f, by="lead")
    assert NAME not in (f.task("T-2")["owns"] or [])
    [gate] = f.approvals("scenario_change")
    assert gate["payload"]["files"] == [NAME]
    approve(f, out["approval_id"])
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "approved"
    assert NAME in f.task("T-2")["owns"]


SAYS = f"Context.\n\n1. {QUOTE}, in capitals."


def spec(f, body, by="human", status="approved"):
    """R-1's spec is `body`, approved by `by` (None: nobody approved this text)."""
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE spec SET body = ?, status = ? WHERE item_id = 'R-1'", (body, status))
        if by:
            approvals._approve_spec(c, {"project_id": "demo", "id": "AP-99", "decider_kind": by}, "R-1")
        c.execute("UPDATE spec SET status = ? WHERE item_id = 'R-1'", (status,))
        c.commit()


def lead_order(f, source, quote=QUOTE):
    set_autonomy(f, "autonomous")
    return order(f, by="lead", source=source, quote=quote)


@pytest.mark.parametrize("body, by, status, want", [
    (SAYS, "human", "approved", "approved"),
    (SAYS, "lead", "approved", "proposed"),
    (SAYS, "auto", "approved", "proposed"),
    (SAYS, None, "approved", "proposed"),
    (SAYS, "human", "draft", "proposed"),
    ("1. add(1, 2) returns 3.", "human", "approved", "proposed"),
    ("1. add must\n\nmultiply now", "human", "approved", "proposed"),
], ids=["a person approved it", "the lead approved it", "a rule approved it", "nobody approved this text", "draft",
        "not in the spec", "across paragraphs"])
def test_a_spec_a_person_approved_is_a_source(p, body, by, status, want):
    f = p
    spec(f, body, by, status)
    assert lead_order(f, "spec")["status"] == want


def test_the_order_keeps_who_approved_the_spec(p):
    f = p  # the spec gate of R-1 was approved by the person in the fixture
    out = lead_order(f, "spec", "add(1, 2) returns 3.")
    assert out["status"] == "approved"
    [row] = f.sql("SELECT source, question FROM scenario_change")
    assert row["source"] == "spec" and "approved by a person in AP-" in row["question"]


def test_a_text_the_lead_approved_after_the_person_is_refused(p):
    f = p
    spec(f, SAYS, "lead")  # the person approved another text
    out = lead_order(f, "spec")
    assert out["status"] == "proposed" and "no record that a person approved" in out["source_problem"]


def decision(f, by="human"):
    """The D-number of the decision recorded for a question."""
    aid = question(f, by="human")
    [row] = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                  " json_extract(detail, '$.approval') = ?", aid)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET decider_kind = ? WHERE project_id = 'demo' AND id = ?", (by, aid))
        c.commit()
    return row["object_id"]


def gate_note(f, by="human", replaced=False):
    """A decision recorded for the note a gate was decided with, not for an answer."""
    did = decision(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET gate = 'risky', decision_note = ?, decider_kind = ? WHERE project_id = 'demo' AND"
                  " title = 'What must add do?'", (f"Yes, {QUOTE}.", by))
        if replaced:
            audit.record(c, "demo", "overrode decision", "decision", did, {"new": "D-99", "answer": "No."})
        c.commit()
    return did


def note(f, taken=True):
    with f.c.app.state.flow.conn() as c:
        nid = notes.add(c, "demo", f"Please: {QUOTE}.", "/p/demo", "po")["id"]
        if taken:
            notes.take(c, "demo", [nid], "RUN-1", "po")
        c.commit()
    return nid


@pytest.mark.parametrize("source, want", [
    (decision, "approved"),
    (lambda f: decision(f, "lead"), "proposed"),
    (lambda f: "D-999", "proposed"),
    (note, "approved"),
    (lambda f: note(f, taken=False), "proposed"),
    (question, "approved"),
    (gate_note, "approved"),
    (lambda f: gate_note(f, "lead"), "proposed"),
    (lambda f: gate_note(f, replaced=True), "proposed"),
], ids=["a person's decision", "the lead's decision", "no such decision", "the wish the person typed", "a note not asked yet",
        "a person's answer", "a person's note on a gate", "the lead's note on a gate", "a replaced note"])
def test_the_sources_of_a_lead_order(p, source, want):
    f = p
    assert lead_order(f, source(f))["status"] == want


def test_the_new_sources_are_none_for_a_scenario(p):
    f = p
    spec(f, SAYS)
    with f.c.app.state.flow.conn() as c:
        assert scenario_change.check_source(c, "demo", "spec", QUOTE)[0]
    nid = note(f)
    with f.c.app.state.flow.conn() as c:
        assert scenario_change.check_source(c, "demo", nid, QUOTE)[0]


def test_the_reviewer_is_asked_to_check_the_source(p):
    f = p
    lead_order(f, question(f))
    with f.c.app.state.flow.conn() as c:
        assert "really ask for this change" in scenario_change.review_question(c, "demo", "T-2")


def test_without_an_open_test_task_the_order_is_refused(p):
    f = p
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")
        c.commit()
    assert code_of(lambda: order(f)) == "NO_OPEN_TEST_TASK"


def test_a_person_orders_files_on_the_route(p):
    f = p
    r = f.post("/tasks/T-1/scenario-change", {"files": [NAME], "reason": WHY}, headers=UI)
    assert r.status_code == 201 and r.json()["status"] == "approved", r.text


def test_the_builders_own_edit_of_a_named_file_is_not_merged(p):
    f = p
    f.script.on["backend-dev"] = builder({"add.py": NEW_CODE, NAME: "# nothing left to fail\n"})

    async def approves(client, text, tools):
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": n, "text": "read"}
                                                    for n in ("add.py", NAME) if n in text])

    f.script.on["reviewer"] = approves
    order(f)
    build(f)
    r = request(f)  # the two edits clash in the check, which takes the test task's branch in
    assert r.status_code == 409 and NAME in r.text, r.text
    assert on_main(f, NAME) == PROJECT.strip()


def test_a_named_file_made_a_link_is_not_merged(p):
    f = p
    order(f)
    build(f)
    tree = Path(f.task("T-2")["worktree_path"])
    (tree / NAME).unlink()
    (tree / NAME).symlink_to("add.py")
    f.git("-C", str(tree), "commit", "-qam", "a link")
    pin = {"named": [NAME], "commit": f.git("-C", str(tree), "rev-parse", "HEAD")}
    assert code_of(lambda: scenario_change.require_files(str(f.repo), pin, "T-2")) == "TESTS_REMOVED"


def test_the_merge_card_does_not_say_a_named_file_stays_out(p):
    f = p
    order(f)
    build(f)
    gate = f.ok(request(f), 201)["approval"]
    assert gate["payload"]["tests_with"]["task"] == "T-2"
    assert NAME not in gate["payload"].get("tests_outside", [])


@pytest.mark.parametrize("extra", ["test_ok.py", "conftest.py", "tests/test_more.py"])
def test_the_writer_takes_no_unnamed_test_file_to_main_itself(p, extra):
    f = p
    writes(f, {NAME: NEW_TESTS, extra: "# nothing left to fail\n"})

    async def approves(client, text, tools):  # even a reviewer that lets the other file pass
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": n, "text": "read"}
                                                    for n in ("add.py", extra) if n in text])

    f.script.on["reviewer"] = approves
    order(f)
    build(f)
    merge(f)
    r = request(f, "T-2")
    assert r.status_code == 409 and extra in r.text and "not named" in r.text, r.text


OLD = ["tests/acceptance/test_old.py", "tests/acceptance/R-9/test_old.py"]


@pytest.mark.parametrize("name", OLD, ids=["in no folder", "in a folder of no item"])
def test_an_acceptance_file_with_no_spec_changes_with_the_code(p, name):
    f = p
    (f.repo / name).parent.mkdir(parents=True, exist_ok=True)
    commit_in(f.repo, {name: PROJECT, NAME: OK_TESTS}, "an acceptance test nobody specified")
    writes(f, {name: NEW_TESTS})
    assert order(f, files=[name])["status"] == "approved"
    build(f)
    merge(f)
    assert on_main(f, name) == NEW_TESTS.strip()
    merge(f, "T-2")
    assert on_main(f, name) == NEW_TESTS.strip()


def test_an_acceptance_folder_of_an_item_with_a_spec_cannot_be_named(p):
    f = p
    name = "tests/acceptance/R-9/test_old.py"
    (f.repo / name).parent.mkdir(parents=True)
    commit_in(f.repo, {name: PROJECT}, "tests of R-9")
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('demo', 'R-9', 'x', 'draft')")
        c.commit()
    assert code_of(lambda: order(f, files=[name])) == "NOT_A_TEST_FILE"


def test_without_an_open_test_task_the_refusal_says_what_to_do(p):
    f = p
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-2'")
        c.commit()
    with pytest.raises(GateError) as e:
        order(f)
    assert e.value.code == "NO_OPEN_TEST_TASK" and "Next step:" in e.value.message


@pytest.mark.parametrize("files, code", [
    ([f"tests/test_{n}.py" for n in range(21)], "BAD_CHANGE"),
    (["tests/test_" + "x" * 200 + ".py"], "NOT_A_TEST_FILE"),
], ids=["21 files", "a path over 200 characters"])
def test_the_limits_of_the_named_files(p, files, code):
    f = p
    (f.repo / "tests").mkdir(exist_ok=True)
    commit_in(f.repo, {name: "X = 1\n" for name in files}, "many files")
    assert code_of(lambda: order(f, files=files)) == code


def dies(files):
    """A builder whose run ends without a report, as a stalled one: `files` committed, if any."""
    async def fn(client, text, tools):
        if files:
            commit_in(client.options.cwd, files)
        raise RuntimeError("the builder died")
    return fn


def stuck_builder(f, kind, files):
    """T-1 stalled again after one restart: stuck, with no run left."""
    f.script.on["backend-dev"] = dies(files)
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.until(lambda: not f.sql("SELECT 1 FROM run WHERE task_id = 'T-1' AND status = 'running'"), "the run to end")
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", stall.STALLED_AGAIN, "stalled again", kind)
    f.wait_task("T-1", "stuck")


@pytest.mark.parametrize("kind, files", [("builder_restart", {}), ("review", {"add.py": NEW_CODE})],
                         ids=["its builder", "its review step"])
def test_a_late_order_brings_the_stuck_code_task_back(p, kind, files):
    f = p
    stuck_builder(f, kind, files)
    f.script.on["backend-dev"] = builder({"add.py": NEW_CODE})
    order(f)
    f.ok(f.post("/tasks/T-2/assign"), 201)
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"] and f.sql(
        "SELECT 1 FROM test_result WHERE task_id = 'T-1' AND outcome = 'pass'"), "the code task to be checked and reviewed")
    f.wait_task("T-1", "review")
    f.until(lambda: any(a["task_id"] == "T-1" for a in f.approvals("merge")) or request(f).status_code == 201,
            "the merge card of the code task")  # a check of its own may be running
    merge(f)
    assert on_main(f, NAME) == NEW_TESTS.strip() and "add A B" in on_main(f, "add.py")


def test_a_stuck_code_task_whose_run_still_lives_is_left_to_it(p):
    f, release = p, threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", stall.STALLED_AGAIN, "stalled", "builder_restart")
    order(f)
    f.ok(f.post("/tasks/T-2/assign"), 201)
    review_of_tests(f)
    f.c.portal.call(asyncio.sleep, 1)
    assert_left_alone(f)
    release.set()


def assert_left_alone(f):
    assert f.task("T-1")["status"] == "stuck"
    assert not f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-1' AND action IN ('task restarted', 'review retried')")


def test_a_code_task_that_is_stuck_no_longer_is_left_alone(p):
    f = p
    stuck_builder(f, "review", {})
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-1'")
        c.commit()
    f.c.portal.call(f.c.app.state.flow._wake_for_tests, "demo", "T-1")  # no refusal either


def test_a_task_with_no_files_change_takes_its_own_test_files(p):
    f = p
    writes(f, {})
    f.script.on["backend-dev"] = builder({"add.py": NEW_CODE, NAME: NEW_TESTS})

    async def approves(client, text, tools):  # the file is outside the builder's owns: it needs a line of its own
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": n, "text": "read"}
                                                    for n in ("add.py", NAME) if n in text])

    f.script.on["reviewer"] = approves
    build(f)
    merge(f)
    assert on_main(f, NAME) == NEW_TESTS.strip()


def open_question(f):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        flow._raise_gate(c, "demo", "stuck", "what now?", task_id="T-1", payload={"question": "what now?"})
        c.commit()


def a_person_stopped_it(f):
    with f.c.app.state.flow.conn() as c:
        stops.stop_work(c, "demo", "T-1")
        c.commit()


def a_second_change_waits(f):
    commit_in(f.repo, {"test_second.py": OK_TESTS}, "another file")
    assert order(f, files=["test_second.py"], by="lead")["status"] == "proposed"


def a_person_set_it_stuck(f):
    with f.c.app.state.flow.conn() as c:
        for to in ("ready", "building", "stuck"):
            tasks.apply_transition(c, "demo", "T-1", to, actor_type="human", actor_id="po", via="api")
        c.commit()


@pytest.mark.parametrize("kind, holds", [
    ("builder_restart", open_question), ("builder_restart", a_person_stopped_it),
    ("builder_restart", a_second_change_waits), ("review", a_second_change_waits),
    ("builder_restart", a_person_set_it_stuck),
], ids=["an open question", "a person's stop", "a second change", "a second change, at its review", "set by a person"])
def test_a_stuck_code_task_that_something_else_holds_stays_stuck(p, kind, holds):
    f = p
    stuck_builder(f, kind, {})
    holds(f)
    order(f)
    f.ok(f.post("/tasks/T-2/assign"), 201)
    review_of_tests(f)
    f.c.portal.call(asyncio.sleep, 1)
    assert_left_alone(f)


def test_a_card_raised_again_carries_the_test_change(p):
    f = p
    order(f)
    build(f)
    old = f.ok(request(f), 201)["approval"]
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET owns = '[\"other.py\"]' WHERE id = 'T-1'")  # the card shows the wrong files now
        c.commit()
    f.decide(old["id"])
    new = f.until(lambda: [a for a in f.approvals("merge") if a["id"] != old["id"] and a["status"] == "open"],
                  "the card raised again")[0]
    assert new["payload"]["scenario_changes"] == old["payload"]["scenario_changes"]
    assert NAME not in new["payload"].get("tests_outside", [])
    f.ok(f.decide(new["id"]))
    f.wait_task("T-1", "done")
    assert on_main(f, NAME) == NEW_TESTS.strip()
