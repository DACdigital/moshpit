"""A project whose accepted test command is unittest: moshpit runs the acceptance tests with its own runner and tells
the test-agent which kind of tests to write."""

import pytest

from moshpit.flow import acceptance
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


@pytest.mark.parametrize("test_line,own,unittest_text", [
    ("python3 -m unittest", False, True), ("python3 -m pytest", False, False), ("python3 -m unittest", True, False),
], ids=["unittest", "pytest", "unittest with its own acceptance command"])
def test_the_test_task_says_which_tests_to_write(build_api, test_line, own, unittest_text):
    client, f = build_api(acceptance=True, **({"acceptance_command": "run-them {item}"} if own else {}))
    with client:
        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        f.script.on["po-agent"] = po
        with f.c.app.state.flow.conn() as c:
            set_command(c, "test", test_line)
        f.ok(f.decide(to_scenario_gate(f)["id"]))
        said = f.task("T-2")["description"]
    for words in ("unittest.TestCase", "IsolatedAsyncioTestCase", "self.subTest(viewport="):
        assert (words in said) is unittest_text
    assert ("parametrize" in said) is not unittest_text
