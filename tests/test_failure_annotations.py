"""tests/failure_annotations.py: on GitHub Actions a failed test becomes one error annotation, named by its test id.

Real pytest runs in a throwaway folder; what counts is the lines of their output that GitHub reads as commands."""

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.failure_annotations import Annotations, escape, escape_property

pytest_plugins = ["pytester"]

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "tests.yml"
PLUGIN = ("-p", "tests.failure_annotations", "-p", "no:cacheprovider")


@pytest.fixture(autouse=True)
def plugin_path(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(WORKFLOW.parents[2]))  # the inner runs load the plugin from this checkout


@pytest.fixture
def on_actions(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")


def commands(result):
    """The output lines a GitHub runner takes as workflow commands: `::` first, after any leading space."""
    return [line for line in result.outlines if line.lstrip().startswith("::")]


def run(pytester, source, *args):
    pytester.makepyfile(test_it=source)
    return pytester.runpytest_subprocess(*PLUGIN, *args)


def test_a_failed_test_is_named_with_its_file_line_and_first_error_line(pytester, on_actions):
    result = run(pytester, """
        def test_broken():
            raise ValueError("first line\\nsecond line")
    """)

    assert commands(result) == ["::error file=test_it.py,line=1,title=test_it.py%3A%3Atest_broken::test_it.py::test_broken: ValueError: first line"]


@pytest.mark.parametrize("when", ["setup", "teardown"])
def test_a_fixture_error_is_named_too(pytester, on_actions, when):
    before = 'raise OSError("no disk")' if when == "setup" else "pass"
    after = 'raise OSError("no disk")' if when == "teardown" else "pass"
    result = run(pytester, f"""
        import pytest

        @pytest.fixture
        def broken():
            {before}
            yield
            {after}

        def test_uses_it(broken):
            pass
    """)

    assert [line.split("::", 2)[2] for line in commands(result)] == ["test_it.py::test_uses_it: OSError: no disk"]


def test_a_test_that_fails_and_then_errs_in_teardown_is_named_once(pytester, on_actions):
    result = run(pytester, """
        import pytest

        @pytest.fixture
        def broken():
            yield
            raise OSError("later")

        def test_both(broken):
            raise ValueError("sooner")
    """)

    assert [line.split("::", 2)[2] for line in commands(result)] == ["test_it.py::test_both: ValueError: sooner"]


def test_a_test_file_that_does_not_load_is_named(pytester, on_actions):
    result = run(pytester, "import no_such_module_here\n")

    assert len(commands(result)) == 1
    assert commands(result)[0].startswith("::error file=test_it.py,line=1,title=test_it.py::")


def test_passed_skipped_and_expected_failures_are_not_named(pytester, on_actions):
    result = run(pytester, """
        import pytest

        def test_ok():
            pass

        @pytest.mark.skip(reason="not here")
        def test_skipped():
            pass

        @pytest.mark.xfail(reason="known")
        def test_expected():
            raise ValueError
    """)

    result.assert_outcomes(passed=1, skipped=1, xfailed=1)
    assert commands(result) == []


@pytest.mark.parametrize("value", [None, "false"], ids=["not set", "false"])
def test_outside_github_actions_nothing_is_written(pytester, monkeypatch, value):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if value:
        monkeypatch.setenv("GITHUB_ACTIONS", value)

    result = run(pytester, "def test_broken():\n    raise ValueError\n")

    result.assert_outcomes(failed=1)
    assert commands(result) == []


def test_one_run_names_ten_tests_at_most(pytester, on_actions):
    result = run(pytester, """
        import pytest

        @pytest.mark.parametrize("n", range(12))
        def test_broken(n):
            raise ValueError
    """)

    result.assert_outcomes(failed=12)
    assert len(commands(result)) == 10


def test_a_test_name_and_message_cannot_end_the_annotation_or_start_a_command(pytester, on_actions):
    result = run(pytester, """
        import pytest

        @pytest.mark.parametrize("n", [0], ids=["a,b::c%d"])
        def test_hostile(n):
            raise ValueError("50% done\\r::warning::from the test\\n::error::from the test")
    """, "--tb=no", "-rN")  # pytest prints no message itself: every command line here is the plugin's

    assert commands(result) == [
        "::error file=test_it.py,line=3,title=test_it.py%3A%3Atest_hostile[a%2Cb%3A%3Ac%25d]::test_it.py::test_hostile[a,b::c%25d]: ValueError: 50%25 done"]


def test_a_file_name_with_separators_is_escaped(pytester, on_actions):
    pytester.makepyfile(**{"test_a,b%c": "def test_broken():\n    raise ValueError\n"})

    result = pytester.runpytest_subprocess(*PLUGIN)

    assert commands(result)[0].startswith("::error file=test_a%2Cb%25c.py,line=1,title=test_a%2Cb%25c.py%3A%3A")


def test_under_xdist_each_failure_is_written_once_on_its_own_line(pytester, on_actions):
    result = run(pytester, """
        def test_broken():
            raise ValueError

        def test_ok():
            pass
    """, "-n", "2")

    assert len(commands(result)) == 1
    assert commands(result)[0].startswith("::error file=test_it.py,line=1,")


@pytest.mark.parametrize(("write", "written"), [(escape, "a%25 %0D%0A :,"), (escape_property, "a%25 %0D%0A %3A%2C")],
                         ids=["message", "property"])
def test_line_ends_and_separators_are_written_as_codes(write, written):
    assert write("a% \r\n :,") == written


def test_a_failure_with_an_empty_message_is_still_named():
    annotations = Annotations()

    annotations.pytest_runtest_logreport(SimpleNamespace(failed=True, nodeid="t.py::t", location=("t.py", 0, "t"),
                                                         longrepr=""))

    assert list(annotations.failed.values()) == ["::error file=t.py,line=1,title=t.py%3A%3At::t.py::t: "]


@pytest.mark.parametrize("job", ["pytest-part", "git-matrix-part"])
def test_the_ci_test_call_names_failures_and_prints_no_command_of_a_test(pytester, on_actions, monkeypatch, job):
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][job]["steps"]
    script = next(s["run"] for s in steps if "scripts/test.sh" in s.get("run", "")).replace("\\\n", " ")
    call = shlex.split(next(line for line in script.splitlines() if "scripts/test.sh" in line))
    plugins = [word for flag, word in zip(call, call[1:], strict=False) if flag == "-p"]
    assert "tests.failure_annotations" in plugins
    flags = [word for word in call if word.startswith("-rf") or word == "--force-short-summary"]
    monkeypatch.setenv("CI", "true")  # pytest then prints whole messages in its summary

    result = run(pytester, """
        def test_hostile():
            raise ValueError("boom\\n::error::from the test")
    """, *flags)

    assert any(line.startswith("FAILED test_it.py::test_hostile") for line in result.outlines)
    assert [line.split("::", 2)[2] for line in commands(result)] == ["test_it.py::test_hostile: ValueError: boom"]
