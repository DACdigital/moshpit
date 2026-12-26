"""A project whose accepted test command is unittest: moshpit runs the acceptance tests with its own runner and tells
the test-agent which kind of tests to write."""

import pytest

from moshpit import commands
from moshpit.flow import acceptance, builder_prompt, service
from moshpit.gates import tasks
from tests.command_store import set_command
from tests.test_acceptance import S1, S2, to_scenario_gate

TARGET = "tests/acceptance/{item}"


@pytest.mark.parametrize("argv,python", [
    (["python3", "-m", "unittest"], ["python3"]),
    (["python3", "-m", "unittest", "discover", "-s", "tests"], ["python3"]),
    ([".venv/bin/python3.12", "-m", "unittest"], [".venv/bin/python3.12"]),
    (["uv", "run", "--frozen", "python", "-m", "unittest"], ["uv", "run", "--frozen", "python"]),
    (["unittest"], None),
    (["python3", "check.py", "-m", "unittest"], None),
    (["uv", "run", "other", "-m", "unittest"], None),
    (["sh", "-c", "python3 -m unittest && mypy"], None),
], ids=["python -m", "with arguments", "a versioned python in a venv", "uv", "no python", "a script",
        "another program", "a shell line"])
def test_a_unittest_call_gives_its_python_and_the_runner(argv, python):
    got = acceptance.default_command(argv)
    assert got == (None if python is None else [*python, acceptance.UNITTEST_RUNNER, TARGET, "{results}"])


@pytest.mark.parametrize("body,outcome,ok", [("pass", "pass", True), ("self.fail('wrong sum')", "fail", False),
                                             ("self.skipTest('later')", "not-run", False)],
                         ids=["passes", "fails", "skipped"])
def test_a_unittest_project_gets_a_result_per_scenario(tmp_path, body, outcome, ok):
    folder = tmp_path / "wt" / "tests" / "acceptance" / "R-1"
    folder.mkdir(parents=True)
    (folder / "test_story.py").write_text(f"import unittest\nclass T(unittest.TestCase):\n    def test_s1(self): {body}\n")
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}],
            "command": acceptance.default_command(["python3", "-m", "unittest"])}
    got = acceptance.run({}, spec, tmp_path / "wt", tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    assert got["ok"] is ok and [s["outcome"] for s in got["scenarios"]] == [outcome]


@pytest.mark.parametrize("sizes,outcome", [('"phone", "desktop"', "pass"), ('"phone",', "not-run")],
                         ids=["every size ran", "a size never ran"])
def test_moshpit_reads_the_screen_sizes_the_runner_writes(tmp_path, sizes, outcome):
    folder = tmp_path / "wt" / "tests" / "acceptance" / "R-1"
    folder.mkdir(parents=True)
    (folder / "test_story.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_s1(self):\n"
        f"        for size in ({sizes}):\n            with self.subTest(viewport=size):\n                pass\n")
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}], "viewports": ["phone", "desktop"],
            "command": acceptance.default_command(["python3", "-m", "unittest"])}
    got = acceptance.run({}, spec, tmp_path / "wt", tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    assert [s["outcome"] for s in got["scenarios"]] == [outcome]


@pytest.mark.parametrize("source", [
    "def test_s1(): pass\n",
    "raise ModuleNotFoundError(\"No module named 'pytest'\")\n",
], ids=["plain pytest functions", "pytest is not installed"])
def test_tests_that_the_runner_cannot_find_have_to_be_written_again(tmp_path, source):
    folder = tmp_path / "wt" / "tests" / "acceptance" / "R-1"
    folder.mkdir(parents=True)
    (folder / "test_story.py").write_text(source)
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}],
            "command": acceptance.default_command(["python3", "-m", "unittest"])}
    got = acceptance.run({}, spec, tmp_path / "wt", tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    said = service.merge_check_message({"reason": "acceptance_fail", "item": "R-1", **got}, "main")
    assert not got["ok"] and "Ask for the tests again" in said and "fix the feature" not in said


def test_a_command_that_fails_before_writing_results_is_not_read_as_no_test_found(tmp_path):
    (tmp_path / "wt").mkdir()
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}], "command": ["sh", "-c", "exit 5"]}
    got = acceptance.run({}, spec, tmp_path / "wt", tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    assert got["scenarios"][0]["message"] == "the acceptance command failed (exit 5)"
    assert "untested" not in got["scenarios"][0]


@pytest.mark.parametrize("test_line,own,unittest_text", [
    ("python3 -m unittest", None, True), ("python3 -m pytest", None, False),
    ("python3 -m unittest", "accepted", False), ("python3 -m unittest", "waiting", False),
], ids=["unittest", "pytest", "its own acceptance command", "its own acceptance command waits"])
def test_the_test_agent_is_told_which_tests_to_write(build_api, test_line, own, unittest_text):
    client, f = build_api(acceptance=True)
    with client:
        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        f.script.on["po-agent"] = po
        f.ok(f.decide(to_scenario_gate(f)["id"]))
        with f.c.app.state.flow.conn() as c:  # accepted after the scenarios: what counts is the start of the test-agent
            set_command(c, "test", test_line)
            if own == "accepted":
                set_command(c, "acceptance", "run-them {item}")
            elif own == "waiting":
                commands.note_repo(c, "demo", "acceptance", "run-them {item}", ".moshpit/project.yaml", None)
                c.commit()
            said = builder_prompt.builder_prompt(c, tasks.get(c, "demo", "T-2"))
            c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                      " created_by, created_at) VALUES ('demo', 'T-9', 'u9', 'R-1', 'build', 'Another', 'test-agent',"
                      " 'ready', 'task/T-9', 'po', 'now')")
            other = acceptance.writing_guide(c, tasks.get(c, "demo", "T-9"))
            c.rollback()
    for words in ("unittest.TestCase", "IsolatedAsyncioTestCase", "self.subTest(viewport="):
        assert (words in said) is unittest_text
    assert ("parametrize" in said) is not unittest_text
    assert "test_s1_" in said and "S1, S2" in said
    assert ("this replaces what the task text says about pytest" in said) is unittest_text
    assert other is None  # only the item's own test task is told
