"""tools/check_skips.py: the skip gate matches by node id and reason, not by line, and fails closed."""

import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from tools import check_skips

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "check_skips.py"

REASON = "root can write to a read-only directory"
NODE = "tests/test_flow.py::test_a_test"


def junit_xml(cases):
    """A junit xml body. Each case is (classname, name, message, skip_text[, skip_type]); message None is
    a passed test and skip_type None omits the type attribute. skip_text is the location text inside
    <skipped>: real pytest puts "path:line: reason" there, and the gate must never read it."""
    body = []
    for classname, name, message, skip_text, *rest in cases:
        skip_type = rest[0] if rest else "pytest.skip"
        if message is None:
            body.append(f'<testcase classname="{escape(classname)}" name="{escape(name)}" time="0.001" />')
        else:
            type_attr = f' type="{skip_type}"' if skip_type is not None else ""
            body.append(
                f'<testcase classname="{escape(classname)}" name="{escape(name)}" time="0.001">'
                f'<skipped{type_attr} message="{escape(message)}">{escape(skip_text)}</skipped>'
                "</testcase>"
            )
    return (
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
        + "".join(body)
        + "</testsuite></testsuites>"
    )


def skip(classname, name, message, line, skip_type="pytest.skip"):
    """A skipped testcase whose junit location text says `line`, the part a moved source line changes."""
    return (classname, name, message, f"/repo/{classname.replace('.', '/')}.py:{line}: {message}", skip_type)


def write(tmp_path, xml_text, allowed_lines):
    junit = tmp_path / "junit.xml"
    junit.write_text(xml_text)
    allowed = tmp_path / "allowed-skips.txt"
    allowed.write_text("\n".join(allowed_lines) + "\n")
    return junit, allowed


def run(tmp_path, xml_text, allowed_lines):
    junit, allowed = write(tmp_path, xml_text, allowed_lines)
    return check_skips.main(["--junit", str(junit), "--allowed", str(allowed)])


@pytest.mark.parametrize(
    ("xml_text", "allowed_lines", "expected"),
    [
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]),
            [f"{NODE}: {REASON}"],
            [],
            id="an allowed skip passes",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow_templates", "test_the_template_is_read_only[default]", "r", 80)]),
            ["tests/test_flow_templates.py::test_the_template_is_read_only[default]: r"],
            [],
            id="a parametrized node id matches with its parameter id",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]),
            [],
            [f"{NODE}: not in the allow list (skipped: {REASON})"],
            id="an unknown skip fails",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]),
            [f"{NODE}: some other reason"],
            [f"{NODE}: allowed reason 'some other reason', skipped with {REASON!r}"],
            id="the same test with a different reason fails",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 999)]),
            [f"{NODE}: {REASON}"],
            [],
            id="a moved line still passes: the location text says 999 and the gate never reads it",
        ),
        pytest.param(
            junit_xml([("tests.test_flow", "test_a_test", REASON, "/elsewhere/test_flow.py:12: " + REASON)]),
            [f"{NODE}: {REASON}"],
            [],
            id="a different path in the location text still passes: classname and name give the node id",
        ),
        pytest.param(
            junit_xml([
                skip("tests.test_flow", "test_a_test", REASON, 532),
                skip("tests.test_cover", "test_b_test", "root reads any file", 219),
            ]),
            [f"{NODE}: {REASON}", "tests/test_cover.py::test_b_test: root reads any file"],
            [],
            id="several skips, all allowed",
        ),
        pytest.param(
            junit_xml([
                skip("tests.test_flow", "test_a_test", REASON, 532),
                skip("tests.test_cover", "test_b_test", "root reads any file", 219),
            ]),
            [f"{NODE}: {REASON}"],
            ["tests/test_cover.py::test_b_test: not in the allow list (skipped: root reads any file)"],
            id="one unexpected skip among allowed ones names only itself",
        ),
        pytest.param(
            junit_xml([("tests.test_flow", "test_a_test", None, "")]),
            [f"{NODE}: {REASON}"],
            [],
            id="a run that skipped nothing passes, and a stale allow entry is not fatal",
        ),
        pytest.param(
            junit_xml([("tests.test_flow", "test_a_test", None, "")]),
            [],
            [],
            id="no skips and an empty allow list pass",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", "a & b < c", 3)]),
            ["tests/test_flow.py::test_a_test: a & b < c"],
            [],
            id="a reason with xml characters matches after unescaping",
        ),
        pytest.param(
            junit_xml([skip("tests.test_push_untrusted_git_dir_acceptance", "test_a_test",
                            "needs the moshpit mirror: the push source must be a repo agents cannot write",
                            532, "pytest.xfail")]),
            [],
            [],
            id="an expected failure is not a skip: type pytest.xfail is ignored",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532, "pytest.skip")]),
            [],
            [f"{NODE}: not in the allow list (skipped: {REASON})"],
            id="a skip typed pytest.skip counts",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532, None)]),
            [],
            [f"{NODE}: not in the allow list (skipped: {REASON})"],
            id="a skip with no type attribute counts",
        ),
        pytest.param(
            junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532, "pytest.some_other_type")]),
            [],
            [f"{NODE}: not in the allow list (skipped: {REASON})"],
            id="a skip with any other type counts",
        ),
    ],
)
def test_check_table(tmp_path, xml_text, allowed_lines, expected):
    junit, allowed = write(tmp_path, xml_text, allowed_lines)
    skips = check_skips.parse_junit(junit)
    assert check_skips.check(skips, check_skips.parse_allowed(allowed)) == expected


def test_node_id_maps_the_classname_to_a_path():
    assert check_skips.node_id("tests.test_flow", "test_a") == "tests/test_flow.py::test_a"
    assert check_skips.node_id("test_flow", "test_a[param]") == "test_flow.py::test_a[param]"
    with pytest.raises(check_skips.SkipCheckError):
        check_skips.node_id("", "test_a")


def test_main_exits_0_when_every_skip_is_allowed(tmp_path, capsys):
    assert run(tmp_path, junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]), [f"{NODE}: {REASON}"]) == 0
    assert "1 skipped test(s)" in capsys.readouterr().out


def test_main_exits_1_and_lists_the_violations(tmp_path, capsys):
    code = run(tmp_path, junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]), [])
    assert code == 1
    out = capsys.readouterr().out
    assert "Skipped tests outside the allow list:" in out
    assert NODE in out


@pytest.mark.parametrize(
    ("junit_text", "allowed_lines"),
    [
        pytest.param("not xml at all", [], id="xml that does not parse"),
        pytest.param("", [], id="an empty junit file"),
        pytest.param("<testsuites></testsuites>", [], id="no test cases at all"),
        pytest.param("<testsuites><testsuite /></testsuites>", [], id="a testsuite without testcases"),
    ],
)
def test_bad_junit_fails_closed(tmp_path, junit_text, allowed_lines, capsys):
    assert run(tmp_path, junit_text, allowed_lines) == 2
    assert "check_skips:" in capsys.readouterr().err


def test_missing_junit_file_fails_closed(tmp_path):
    allowed = tmp_path / "allowed-skips.txt"
    allowed.write_text("")
    assert check_skips.main(["--junit", str(tmp_path / "nope.xml"), "--allowed", str(allowed)]) == 2


@pytest.mark.parametrize("line", ["tests/x.py::t", "no colon here", "tests/x.py:t reason"])
def test_malformed_allow_list_line_fails_closed(tmp_path, line):
    junit = tmp_path / "junit.xml"
    junit.write_text(junit_xml([("tests.test_flow", "test_a_test", None, "")]))
    allowed = tmp_path / "allowed-skips.txt"
    allowed.write_text(line + "\n")
    assert check_skips.main(["--junit", str(junit), "--allowed", str(allowed)]) == 2


def test_missing_allow_list_file_fails_closed(tmp_path):
    junit = tmp_path / "junit.xml"
    junit.write_text(junit_xml([("tests.test_flow", "test_a_test", None, "")]))
    assert check_skips.main(["--junit", str(junit), "--allowed", str(tmp_path / "nope.txt")]) == 2


def test_the_cli_runs_as_a_script(tmp_path):
    junit, allowed = write(tmp_path, junit_xml([skip("tests.test_flow", "test_a_test", REASON, 532)]), [f"{NODE}: {REASON}"])
    ok = subprocess.run([sys.executable, str(TOOL), "--junit", str(junit), "--allowed", str(allowed)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    bad = subprocess.run([sys.executable, str(TOOL), "--junit", str(junit), "--allowed", str(tmp_path / "nope.txt")],
                         capture_output=True, text=True)
    assert bad.returncode == 2