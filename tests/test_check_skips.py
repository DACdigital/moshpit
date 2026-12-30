"""tools/check_skips.py and tests/skip_report.py: the skip gate matches pytest's own node id and the
reason exactly, and fails closed."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tools import check_skips

pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "check_skips.py"
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
CLI_TIMEOUT = 60  # seconds for one run of the tool as a script

REASON = "root can write to a read-only directory"
NODE = "tests/test_flow.py::test_a_test"


def report_json(skips, ran=5):
    """The skip report body: what tests/skip_report.py writes."""
    return json.dumps({"ran": ran, "skips": [{"nodeid": n, "reason": r} for n, r in skips]})


def write(tmp_path, report_text, allowed_lines):
    report = tmp_path / "skips.json"
    report.write_text(report_text)
    allowed = tmp_path / "allowed-skips.txt"
    allowed.write_text("\n".join(allowed_lines) + "\n")
    return report, allowed


def run(tmp_path, report_text, allowed_lines):
    report, allowed = write(tmp_path, report_text, allowed_lines)
    return check_skips.main(["--skips", str(report), "--allowed", str(allowed)])


# Every guard of the gate and the table row(s) that go red when it is removed:
#   exact node id match ........ prefix / substring / missing-param-id rows
#   exact reason match ......... different-reason / reason-prefix rows
#   entry split outside [...] .. param id with ": " row, unbalanced rows
#   no skips is healthy ........ nothing-skipped row
@pytest.mark.parametrize(
    ("skips", "allowed_lines", "expected"),
    [
        pytest.param([(NODE, REASON)], [f"{NODE}: {REASON}"], [], id="an allowed skip passes"),
        pytest.param(
            [("tests/test_flow_templates.py::test_ro[default]", "r")],
            ["tests/test_flow_templates.py::test_ro[default]: r"],
            [],
            id="a parametrized node id matches with its parameter id",
        ),
        pytest.param(
            [("tests/x.py::test_y[a: b]", "r")],
            ["tests/x.py::test_y[a: b]: r"],
            [],
            id="a param id containing ': ' matches",
        ),
        pytest.param(
            [("tests/x.py::test_y[a: b]", "why: because")],
            ["tests/x.py::test_y[a: b]: why: because"],
            [],
            id="a param id and a reason both containing ': ' match",
        ),
        pytest.param([(NODE, REASON)], [], [f"{NODE}: not in the allow list (skipped: {REASON})"], id="an unknown skip fails"),
        pytest.param(
            [(NODE, REASON)],
            [f"{NODE}: some other reason"],
            [f"{NODE}: allowed reason 'some other reason', skipped with {REASON!r}"],
            id="the same test with a different reason fails",
        ),
        pytest.param(
            [(NODE, REASON)],
            [f"{NODE}: root"],
            [f"{NODE}: allowed reason 'root', skipped with {REASON!r}"],
            id="an entry reason that is a prefix of the skip reason fails",
        ),
        pytest.param(
            [(NODE, "root")],
            [f"{NODE}: {REASON}"],
            [f"{NODE}: allowed reason {REASON!r}, skipped with 'root'"],
            id="a skip reason that is a prefix of the entry reason fails",
        ),
        pytest.param(
            [("tests/test_a.py::test_a_b", "r")],
            ["tests/test_a.py::test_a: r"],
            ["tests/test_a.py::test_a_b: not in the allow list (skipped: r)"],
            id="an entry that is a prefix of the skipped id fails",
        ),
        pytest.param(
            [("tests/test_a.py::test_a", "r")],
            ["tests/test_a.py::test_a_b: r"],
            ["tests/test_a.py::test_a: not in the allow list (skipped: r)"],
            id="an entry that extends the skipped id fails",
        ),
        pytest.param(
            [("tests/test_x.py::test_y[default]", "r")],
            ["tests/test_x.py::test_y: r"],
            ["tests/test_x.py::test_y[default]: not in the allow list (skipped: r)"],
            id="an entry without the param id does not cover a param skip",
        ),
        pytest.param(
            [("tests/test_x.py::test_y", "r")],
            ["tests/test_x.py::test_y[default]: r"],
            ["tests/test_x.py::test_y: not in the allow list (skipped: r)"],
            id="an entry with a param id does not cover the bare id",
        ),
        pytest.param(
            [("tests/test_x.py::test_y[default]", "r")],
            ["tests/test_x.py::test_y[acceptance]: r"],
            ["tests/test_x.py::test_y[default]: not in the allow list (skipped: r)"],
            id="an entry for another param id does not cover it",
        ),
        pytest.param(
            [("tests/test_flow.py::test_a_test", "r")],
            ["flow.py::test_a_test: r"],
            ["tests/test_flow.py::test_a_test: not in the allow list (skipped: r)"],
            id="a substring entry fails",
        ),
        pytest.param(
            [("tests/test_flow.py::TestK::test_m", "r")],
            ["tests/test_flow.py::test_m: r"],
            ["tests/test_flow.py::TestK::test_m: not in the allow list (skipped: r)"],
            id="an entry without the class name does not cover a method skip",
        ),
        pytest.param(
            [("tests/test_mod.py", "needs a thing")],
            [],
            ["tests/test_mod.py: not in the allow list (skipped: needs a thing)"],
            id="a module-level skip is an ordinary violation",
        ),
        pytest.param(
            [("tests/test_mod.py", "needs a thing")],
            ["tests/test_mod.py: needs a thing"],
            [],
            id="a module-level skip can be allowed by its real id",
        ),
        pytest.param(
            [(NODE, REASON), ("tests/test_cover.py::test_b", "root reads any file")],
            [f"{NODE}: {REASON}", "tests/test_cover.py::test_b: root reads any file"],
            [],
            id="several skips, all allowed",
        ),
        pytest.param(
            [(NODE, REASON), ("tests/test_cover.py::test_b", "root reads any file")],
            [f"{NODE}: {REASON}"],
            ["tests/test_cover.py::test_b: not in the allow list (skipped: root reads any file)"],
            id="one unexpected skip among allowed ones names only itself",
        ),
        pytest.param([], [f"{NODE}: {REASON}"], [], id="a run that skipped nothing passes"),
        pytest.param([], [], [], id="no skips and an empty allow list pass"),
    ],
)
def test_check_table(tmp_path, skips, allowed_lines, expected):
    report, allowed = write(tmp_path, report_json(skips), allowed_lines)
    parsed = check_skips.parse_report(report)
    assert check_skips.check(parsed, check_skips.parse_allowed(allowed)) == expected


def test_main_exits_0_when_every_skip_is_allowed(tmp_path, capsys):
    assert run(tmp_path, report_json([(NODE, REASON)]), [f"{NODE}: {REASON}"]) == 0
    assert "1 skipped test(s)" in capsys.readouterr().out


def test_main_exits_1_and_lists_the_violations(tmp_path, capsys):
    assert run(tmp_path, report_json([(NODE, REASON)]), []) == 1
    out = capsys.readouterr().out
    assert "Skipped tests outside the allow list:" in out
    assert NODE in out


def test_stale_entries_are_a_warning_not_a_failure(tmp_path, capsys):
    other = "tests/test_cover.py::test_gone"
    code = run(tmp_path, report_json([(NODE, REASON)]), [f"{NODE}: {REASON}", f"{other}: root reads any file"])
    out = capsys.readouterr().out
    assert code == 0
    assert "stale" in out.lower()
    assert other in out
    assert NODE not in out.split("stale", 1)[1]


def test_stale_entries_are_listed_next_to_violations_too(tmp_path, capsys):
    other = "tests/test_cover.py::test_gone"
    assert run(tmp_path, report_json([(NODE, REASON)]), [f"{other}: r"]) == 1
    out = capsys.readouterr().out
    assert NODE in out
    assert other in out


@pytest.mark.parametrize(
    ("report_text", "allowed_lines"),
    [
        pytest.param("not json at all", [], id="a report that does not parse"),
        pytest.param("", [], id="an empty report"),
        pytest.param("[]", [], id="a report that is not an object"),
        pytest.param(json.dumps({"skips": []}), [], id="a report without the ran header"),
        pytest.param(json.dumps({"ran": 0, "skips": []}), [], id="a report of a run that saw no test"),
        pytest.param(json.dumps({"ran": "5", "skips": []}), [], id="a ran header that is not a number"),
        pytest.param(json.dumps({"ran": 5}), [], id="a report without the skips list"),
        pytest.param(json.dumps({"ran": 5, "skips": [{"nodeid": "x"}]}), [], id="a skip without a reason"),
        pytest.param(json.dumps({"ran": 5, "skips": ["x"]}), [], id="a skip that is not an object"),
    ],
)
def test_bad_report_fails_closed(tmp_path, report_text, allowed_lines, capsys):
    assert run(tmp_path, report_text, allowed_lines) == 2
    assert "check_skips:" in capsys.readouterr().err


def test_missing_report_file_fails_closed(tmp_path):
    allowed = tmp_path / "allowed-skips.txt"
    allowed.write_text("")
    assert check_skips.main(["--skips", str(tmp_path / "nope.json"), "--allowed", str(allowed)]) == 2


@pytest.mark.parametrize(
    ("line", "says"),
    [
        pytest.param("tests/x.py::t", "node id: reason", id="no separator"),
        pytest.param("no colon here", "node id: reason", id="no colon"),
        pytest.param("tests/x.py:t reason", "node id: reason", id="a colon without a space"),
        pytest.param("tests/x.py::t[a: reason", "bracket", id="an unclosed bracket"),
        pytest.param("tests/x.py::t]a: reason", "bracket", id="a closing bracket with no opening one"),
        pytest.param("tests/x.py::t[a: b: reason", "bracket", id="an unclosed bracket with a later separator"),
    ],
)
def test_malformed_allow_list_line_fails_closed(tmp_path, line, says, capsys):
    assert run(tmp_path, report_json([]), [line]) == 2
    err = capsys.readouterr().err
    assert line in err
    assert says in err


def test_a_duplicate_node_id_is_an_error_that_names_it(tmp_path, capsys):
    assert run(tmp_path, report_json([]), [f"{NODE}: one reason", "tests/x.py::t: r", f"{NODE}: another reason"]) == 2
    err = capsys.readouterr().err
    assert NODE in err
    assert "duplicate" in err


def test_missing_allow_list_file_fails_closed(tmp_path):
    report = tmp_path / "skips.json"
    report.write_text(report_json([]))
    assert check_skips.main(["--skips", str(report), "--allowed", str(tmp_path / "nope.txt")]) == 2


def reports_of(tmp_path, *bodies):
    paths = []
    for i, body in enumerate(bodies):
        path = tmp_path / f"skips-{i}.json"
        path.write_text(body)
        paths.append(str(path))
    return paths


def test_the_skips_of_every_part_are_judged_together(tmp_path, capsys):
    """A suite split into parts: an entry is stale only when no part skipped it, and an unlisted skip of any part fails."""
    a, b = "tests/test_a.py::t", "tests/test_b.py::t"
    paths = reports_of(tmp_path, report_json([(a, "r")]), report_json([(b, "r")]))
    allowed = tmp_path / "allowed.txt"
    allowed.write_text(f"{a}: r\n{b}: r\ntests/test_c.py::gone: r\n")
    assert check_skips.main(["--skips", *paths, "--allowed", str(allowed)]) == 0
    out = capsys.readouterr().out
    assert out.split("stale", 1)[1].count("tests/test_c.py::gone") == 1
    assert a not in out and b not in out
    allowed.write_text(f"{a}: r\n")
    assert check_skips.main(["--skips", *paths, "--allowed", str(allowed)]) == 1
    assert f"{b}: not in the allow list" in capsys.readouterr().out


def test_a_skip_every_part_reports_counts_once(tmp_path, capsys):
    paths = reports_of(tmp_path, report_json([("tests/test_mod.py", "r")]), report_json([("tests/test_mod.py", "r")]))
    allowed = tmp_path / "allowed.txt"
    allowed.write_text("tests/test_mod.py: r\n")
    assert check_skips.main(["--skips", *paths, "--allowed", str(allowed)]) == 0
    assert "1 skipped test(s)" in capsys.readouterr().out


def test_one_bad_part_report_fails_closed(tmp_path):
    paths = reports_of(tmp_path, report_json([]), report_json([], ran=0))
    allowed = tmp_path / "allowed.txt"
    allowed.write_text("")
    assert check_skips.main(["--skips", *paths, "--allowed", str(allowed)]) == 2


def test_the_cli_runs_as_a_script(tmp_path):
    report, allowed = write(tmp_path, report_json([(NODE, REASON)]), [f"{NODE}: {REASON}"])
    ok = subprocess.run([sys.executable, str(TOOL), "--skips", str(report), "--allowed", str(allowed)],
                        capture_output=True, text=True, timeout=CLI_TIMEOUT)
    assert ok.returncode == 0, ok.stderr
    bad = subprocess.run([sys.executable, str(TOOL), "--skips", str(report), "--allowed", str(tmp_path / "nope.txt")],
                         capture_output=True, text=True, timeout=CLI_TIMEOUT)
    assert bad.returncode == 2


# The workflow's own allow lists: every entry parses, none repeats, and each names a test that exists.
def workflow_allowed_blocks():
    wf = yaml.safe_load(WORKFLOW.read_text())
    blocks = []
    for job in wf["jobs"].values():
        for step in job.get("steps", []):
            block = step.get("env", {}).get("ALLOWED_SKIPS")
            if block:
                blocks.append(block.splitlines())
    return blocks


def test_every_workflow_entry_parses_and_names_a_real_test(tmp_path):
    blocks = workflow_allowed_blocks()
    # the pytest job (the runner's user), then git 2.43 (root)
    assert [len([ln for ln in lines if ln.strip()]) for lines in blocks] == [5, 12]
    for lines in blocks:
        allowed = tmp_path / "allowed.txt"
        allowed.write_text("\n".join(lines) + "\n")
        for node in check_skips.parse_allowed(allowed):
            path, _, rest = node.partition("::")
            name = rest.split("[", 1)[0]
            assert f"def {name}(" in (ROOT / path).read_text(), node


# Real pytest runs: the plugin records pytest's own node ids, and the gate takes them as they are.
SUITE = '''
import pytest


def test_function_skip():
    pytest.skip("function reason")


class TestKlass:
    def test_method_skip(self):
        pytest.skip("method reason")


@pytest.mark.parametrize("p", ["a", "b: c"])
def test_param_skip(p):
    if p == "b: c":
        pytest.skip("param reason")


@pytest.fixture
def skipping_setup():
    pytest.skip("setup reason")


def test_setup_skip(skipping_setup):
    pass


@pytest.fixture
def skipping_teardown():
    yield
    pytest.skip("teardown reason")


def test_teardown_skip(skipping_teardown):
    pass


@pytest.mark.skipif(True, reason="marker reason")
def test_marker_skip():
    pass


@pytest.mark.xfail(reason="expected")
def test_xfail_marker():
    assert False


def test_xfail_call():
    pytest.xfail("expected too")


def test_plain_pass():
    pass
'''
MODULE = 'import pytest\n\npytest.skip("module reason", allow_module_level=True)\n'
EXPECTED_SKIPS = [
    ("test_mod.py", "module reason"),
    ("test_suite.py::TestKlass::test_method_skip", "method reason"),
    ("test_suite.py::test_function_skip", "function reason"),
    ("test_suite.py::test_marker_skip", "marker reason"),
    ("test_suite.py::test_param_skip[b: c]", "param reason"),
    ("test_suite.py::test_setup_skip", "setup reason"),
    ("test_suite.py::test_teardown_skip", "teardown reason"),
]


def suite_run(pytester, monkeypatch, *args):
    """Run the small suite in a real pytest process with the plugin; the report as (path, parsed skips)."""
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("PROBE_FILE", str(pytester.path / "probe.txt"))
    pytester.makepyfile(test_suite=SUITE, test_mod=MODULE)
    pytester.makeconftest(PROBE)
    report = pytester.path / "out" / "skips.json"
    report.parent.mkdir(exist_ok=True)
    result = pytester.runpytest_subprocess("-p", "tests.skip_report", f"--skip-report={report}", "-p", "no:cacheprovider", *args)
    return result, report


# Each pytest process says whether it is an xdist worker and whether the plugin records in it.
PROBE = '''
import os


def pytest_sessionfinish(session):
    config = session.config
    with open(os.environ["PROBE_FILE"], "a") as f:
        f.write(f"worker={hasattr(config, 'workerinput')} records={config.pluginmanager.get_plugin('skip-recorder') is not None}\\n")
'''


@pytest.mark.parametrize(("workers", "expected"), [
    ("0", {"worker=False records=True"}),
    ("2", {"worker=False records=True", "worker=True records=False"}),
])
def test_only_the_controller_records(pytester, monkeypatch, workers, expected):
    suite_run(pytester, monkeypatch, "-n", workers)
    assert set((pytester.path / "probe.txt").read_text().splitlines()) == expected


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_real_run_gives_pytests_own_node_ids_for_every_kind_of_skip(pytester, monkeypatch, workers):
    result, report = suite_run(pytester, monkeypatch, "-n", workers)
    assert result.ret == 0, result.stdout.str()
    assert sorted(check_skips.parse_report(report)) == EXPECTED_SKIPS
    assert [p.name for p in report.parent.iterdir()] == ["skips.json"]  # no temp file left behind


@pytest.mark.parametrize("workers", ["0", "2"])
def test_the_gate_accepts_exactly_the_skips_of_a_real_run(pytester, monkeypatch, workers, capsys):
    _, report = suite_run(pytester, monkeypatch, "-n", workers)
    entries = [f"{node}: {reason}" for node, reason in EXPECTED_SKIPS]
    allowed = pytester.path / "allowed.txt"
    allowed.write_text("\n".join(entries) + "\n")
    assert check_skips.main(["--skips", str(report), "--allowed", str(allowed)]) == 0
    for dropped in range(len(entries)):
        allowed.write_text("\n".join(e for i, e in enumerate(entries) if i != dropped) + "\n")
        assert check_skips.main(["--skips", str(report), "--allowed", str(allowed)]) == 1, entries[dropped]
        assert EXPECTED_SKIPS[dropped][0] in capsys.readouterr().out


def test_the_plugin_writes_nothing_without_the_option(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makepyfile(test_suite=SUITE)
    result = pytester.runpytest_subprocess("-p", "tests.skip_report", "-p", "no:cacheprovider")
    assert result.ret == 0
    assert [p for p in pytester.path.rglob("*") if p.suffix in (".json", ".tmp")] == []
