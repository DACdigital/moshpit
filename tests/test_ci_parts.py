"""tests/ci_part.py and tools/check_parts.py: the CI parts of a suite run every test of it exactly once."""

import json
from pathlib import Path

import pytest

from tools import check_parts

pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parent.parent
SUITE = '''
import pytest


@pytest.mark.parametrize("n", range(8))
def test_many(n):
    pass


def test_skipped():
    pytest.skip("on purpose")


def test_plain():
    pass
'''
ALL = sorted([f"test_suite.py::test_many[{n}]" for n in range(8)] + ["test_suite.py::test_plain", "test_suite.py::test_skipped"])


def run_part(pytester, monkeypatch, part, *args):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makepyfile(test_suite=SUITE)
    report = pytester.path / "out" / f"part-{part.replace('/', '-of-')}.json"
    result = pytester.runpytest_subprocess("-p", "tests.ci_part", f"--ci-part={part}", f"--ci-part-report={report}",
                                           "-p", "no:cacheprovider", *args)
    return result, report


@pytest.mark.parametrize("workers", ["0", "2"])
def test_the_parts_run_every_test_exactly_once(pytester, monkeypatch, workers):
    reports = []
    for k in (1, 2, 3):
        result, report = run_part(pytester, monkeypatch, f"{k}/3", "-n", workers)
        assert result.ret == 0, result.stdout.str()
        reports.append(report)
    data = [json.loads(r.read_text()) for r in reports]
    assert [d["collected"] for d in data] == [ALL] * 3
    assert sorted(t for d in data for t in d["ran"]) == ALL
    assert sorted(len(d["ran"]) for d in data) == [3, 3, 4]
    assert check_parts.main(["--parts", "3", *map(str, reports)]) == 0


@pytest.mark.parametrize("part", ["0/3", "4/3", "1", "a/b", "1/0"])
def test_a_part_that_does_not_exist_runs_nothing_and_says_so(pytester, monkeypatch, part):
    result, _ = run_part(pytester, monkeypatch, part)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--ci-part" in result.stderr.str()


# Says, at the end of each xdist worker, whether the report is already there: only the controller may write it.
PROBE = '''
import os

import pytest


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):
        seen = os.path.exists(session.config.getoption("--ci-part-report"))
        with open(os.environ["PROBE_FILE"], "a") as f:
            f.write(f"{seen}\\n")
'''


def test_a_worker_writes_no_report(pytester, monkeypatch):
    probe = pytester.path / "probe.txt"
    monkeypatch.setenv("PROBE_FILE", str(probe))
    pytester.makeconftest(PROBE)
    result, _ = run_part(pytester, monkeypatch, "1/1", "-n", "2")
    assert result.ret == 0, result.stdout.str()
    assert probe.read_text().split() == ["False", "False"]


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_part_names_its_failed_tests(pytester, monkeypatch, workers):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makepyfile(test_red="""
        import pytest

        @pytest.fixture
        def broken():
            raise RuntimeError("set-up")

        def test_green():
            pass

        def test_in_the_call():
            assert False

        def test_in_the_set_up(broken):
            pass
    """)
    pytester.makepyfile(test_unreadable="import there_is_no_such_module\n")
    path = pytester.path / "part.json"
    pytester.runpytest_subprocess("-p", "tests.ci_part", "--ci-part=1/1", f"--ci-part-report={path}",
                                  "-p", "no:cacheprovider", "--continue-on-collection-errors", "-n", workers)
    assert json.loads(path.read_text())["failed"] == [
        "test_red.py::test_in_the_call", "test_red.py::test_in_the_set_up", "test_unreadable.py"]


def report(part, ran, collected=("a", "b", "c", "d"), of=2):
    return {"part": part, "of": of, "collected": list(collected), "ran": list(ran)}


GOOD = [report(1, ["a", "c"]), report(2, ["b", "d"])]


@pytest.mark.parametrize(
    ("reports", "code", "says"),
    [
        pytest.param(GOOD, 0, "4 tests", id="the parts cover the suite"),
        pytest.param(GOOD[:1], 1, "parts reported", id="a part is missing"),
        pytest.param([GOOD[0], GOOD[0]], 1, "parts reported", id="a part twice"),
        pytest.param([GOOD[0], report(2, ["b"])], 1, "not run: d", id="a test no part ran"),
        pytest.param([GOOD[0], report(2, ["b", "d", "a"])], 1, "run twice: a", id="a test two parts ran"),
        pytest.param([GOOD[0], report(2, ["b", "d", "z"])], 1, "run but not collected: z", id="a test outside the suite"),
        pytest.param([GOOD[0], report(2, ["b", "d"], collected=("a", "b", "c", "d", "e"))], 1, "differ", id="parts collected different suites"),
        pytest.param([report(1, ["a", "c"], of=3), GOOD[1]], 1, "of 3", id="a part cut for another count"),
        pytest.param([report(1, [], collected=()), report(2, [], collected=())], 1, "no tests", id="nothing collected"),
        pytest.param([GOOD[0], {"part": 2}], 2, "not a part report", id="a report with fields missing"),
        pytest.param([GOOD[0], "no json"], 2, "not a part report", id="a report that does not parse"),
        pytest.param([GOOD[0], None], 2, "cannot read", id="a report that is not there"),
    ],
)
def test_the_coverage_check(tmp_path, capsys, reports, code, says):
    paths = []
    for i, body in enumerate(reports):
        path = tmp_path / f"{i}.json"
        if body is not None:
            path.write_text(body if isinstance(body, str) else json.dumps(body))
        paths.append(str(path))
    assert check_parts.main(["--parts", "2", *paths]) == code
    out = capsys.readouterr()
    assert says in out.out + out.err
