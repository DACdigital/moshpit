"""The fail-to-pass tool on a tiny repo: a base commit on main and a head commit on a branch."""

import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.conftest import run_git
from tests.waiting import until
from tools import fail_to_pass

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
CONFTEST ="import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent / 'src'))\n"
BASE_SRC = "def add(a, b):\n    return a\n"  # the bug: b is ignored
FIXED_SRC = "def add(a, b):\n    return a + b\n"
OLD_TEST = "from calc import add\n\n\ndef test_old():\n    assert add(1, 0) == 1\n"
GOOD = "\n\ndef test_good():\n    assert add(1, 2) == 3\n"  # fails on the buggy base
BAD = "\n\ndef test_bad():\n    assert add(2, 0) == 2\n"  # passes on both: does not pin the fix


def write(repo, files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    r = tmp_path / "r"
    r.mkdir()
    run_git(r, "init", "-q", "-b", "main")
    write(r, {"conftest.py": CONFTEST, "src/calc.py": BASE_SRC, "tests/__init__.py": "",
              "tests/test_calc.py": OLD_TEST, "docs/a.md": "a\n"})
    run_git(r, "add", ".")
    run_git(r, "commit", "-q", "-m", "base")
    run_git(r, "checkout", "-q", "-b", "pr")
    return r


def commit(repo, files):
    write(repo, files)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "head")


def check(repo, capsys, body=None, tmp_path=None):
    args = ["--repo", str(repo), "--base", "main"]
    if body is not None:
        f = repo.parent / "body.md"
        f.write_text(body)
        args += ["--pr-body-file", str(f)]
    code = fail_to_pass.main(args)
    return code, capsys.readouterr().out


def test_a_test_that_fails_on_base_and_passes_on_head_is_good(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    code, out = check(repo, capsys)
    assert code == 0
    assert "| `tests/test_calc.py::test_good` | failed (good) | passed |" in out
    assert "test_old" not in out  # unchanged tests are not checked


def test_the_test_runs_use_one_temp_folder_that_is_deleted_afterwards(repo, tmp_path, monkeypatch, capsys):
    disk = tmp_path / "disk"
    disk.mkdir()
    monkeypatch.setenv("PREPUSH_TMP_BASE", str(disk))
    seen = tmp_path / "seen"
    test = f"\n\ndef test_where(tmp_path):\n    open({str(seen)!r}, 'a').write(f'{{tmp_path}}\\n')\n    assert add(1, 2) == 3\n"
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 0, out
    used = seen.read_text().split()
    assert len(used) == 2 and all(Path(line).is_relative_to(disk) for line in used)  # on base and on head
    assert list(disk.iterdir()) == []


def test_the_signal_handlers_of_the_caller_are_back_afterwards(repo, capsys):
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)]
    commit(repo, {"docs/a.md": "changed\n"})
    check(repo, capsys)
    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)] == before


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["term", "hup"])
def test_a_stopped_check_leaves_no_folder_and_no_test_process(repo, tmp_path, signum):
    disk = tmp_path / "disk"
    disk.mkdir()
    pid_file = tmp_path / "pid"
    hang = (f"\n\ndef test_hangs():\n    import os, time\n    open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
            "    time.sleep(60)\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + hang})
    tool = subprocess.Popen(
        [sys.executable, str(Path(fail_to_pass.__file__)), "--repo", str(repo), "--base", "main"],
        env={**os.environ, "PREPUSH_TMP_BASE": str(disk)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    try:
        until(lambda: pid_file.exists() and pid_file.read_text(), "the test run has started")
        assert list(disk.glob("mpt-*"))

        tool.send_signal(signum)

        assert tool.wait(timeout=30) == 128 + signum
        assert list(disk.iterdir()) == []
        until(lambda: not alive(int(pid_file.read_text())), "the test run is gone")
    finally:
        if tool.poll() is None:
            tool.kill()


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGHUP, "time limit"], ids=["term", "hup", "time limit"])
def test_stopping_the_run_around_the_script_stops_the_check_too(tmp_path, how):
    # nested as in prepush.sh: test.sh --wrap around a shell that runs fail-to-pass.sh, which calls test.sh --wrap again
    pid_file = tmp_path / "pid"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text('#!/bin/sh\necho $$ > "$PID_FILE"\nexec sleep 300\n')  # stands for `uv run python tools/...`
    uv.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if k != "TEST_SH_TIMEOUT"}
    env.update(PATH=f"{uv.parent}:{os.environ['PATH']}", PID_FILE=str(pid_file), TEST_SH_IN_SCOPE="1")
    if how == "time limit":
        env["TEST_SH_TIMEOUT"] = "5"  # the outer limit only: the inner one is set far longer below
    outer = subprocess.Popen(
        ["bash", str(SCRIPTS / "test.sh"), "--wrap", "bash", "-c",
         "TEST_SH_TIMEOUT=600 scripts/fail-to-pass.sh || exit 1"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    try:
        until(lambda: pid_file.exists() and pid_file.read_text().strip(), "the check has started")
        if how != "time limit":
            outer.send_signal(how)

        outer.wait(timeout=30)

        until(lambda: not alive(int(pid_file.read_text())), "the check is gone", wait_s=10)
    finally:
        if outer.poll() is None:
            outer.kill()
        if pid_file.exists() and alive(int(pid_file.read_text())):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_a_test_that_passes_on_base_is_suspect_and_fails_the_check(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    code, out = check(repo, capsys)
    assert code == 1
    assert "| `tests/test_calc.py::test_bad` | PASSED (suspect) | passed |" in out
    assert "**Suspect:** `tests/test_calc.py::test_bad`" in out
    assert "test_good` | failed (good)" in out


def test_an_exemption_in_the_pr_body_lets_it_pass_and_is_shown_with_its_reason(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    body = "Fixes add.\n\nfail-to-pass exempt: tests/test_calc.py::test_bad: characterisation of a case that already worked\n"
    code, out = check(repo, capsys, body)
    assert code == 0
    assert "- Exempt: `tests/test_calc.py::test_bad`: characterisation of a case that already worked" in out
    assert "Suspect" not in out


def test_an_exemption_without_a_reason_does_not_count(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + BAD})
    code, out = check(repo, capsys, "fail-to-pass exempt: tests/test_calc.py::test_bad:\n")
    assert code == 1


def test_a_changed_test_is_checked_but_a_comment_only_change_is_not(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC,
                  "tests/test_calc.py": OLD_TEST.replace("add(1, 0) == 1", "add(1, 2) == 3  # now pins the sum")})
    code, out = check(repo, capsys)
    assert code == 0 and "`tests/test_calc.py::test_old` | failed (good)" in out
    assert fail_to_pass.test_functions("def test_a():\n    x = 1\n") == fail_to_pass.test_functions(
        "def test_a():\n    x = 1  # same\n")


def test_a_docs_only_change_is_exempt(repo, capsys):
    commit(repo, {"docs/a.md": "changed\n"})
    code, out = check(repo, capsys)
    assert code == 0 and "Result: exempt" in out


def test_a_test_only_change_is_exempt(repo, capsys):
    commit(repo, {"tests/test_calc.py": OLD_TEST + BAD})
    code, out = check(repo, capsys)
    assert code == 0 and "Result: exempt" in out


def test_source_change_without_a_test_is_reported_not_failed(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC})
    code, out = check(repo, capsys)
    assert code == 0 and "no test was added or changed" in out


def test_a_test_that_needs_a_new_name_fails_by_import_and_is_listed_for_the_reviewer(repo, capsys):
    new_test = "\n\ndef test_sub():\n    from calc import sub\n    assert sub(3, 1) == 2\n"
    commit(repo, {"src/calc.py": FIXED_SRC + "\n\ndef sub(a, b):\n    return a - b\n",
                  "tests/test_calc.py": OLD_TEST + "from calc import sub\n" + new_test})
    code, out = check(repo, capsys)
    assert code == 0
    assert "fails by import (look)" in out and "A reviewer must look" in out


def test_a_test_that_fails_on_head_fails_the_check(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + "\n\ndef test_wrong():\n    assert add(1, 1) == 3\n"})
    code, out = check(repo, capsys)
    assert code == 1 and "**Fails on head:** `tests/test_calc.py::test_wrong`" in out


def test_exemption_lines_are_parsed_by_test_id_and_reason():
    body = "x\nfail-to-pass exempt: tests/a.py::TestC::test_x: why: because\n  fail-to-pass exempt: tests/b.py::t:   ok  \n"
    assert fail_to_pass.exemptions(body) == {"tests/a.py::TestC::test_x": "why: because", "tests/b.py::t": "ok"}


def untracked(repo):
    return run_git(repo, "status", "--porcelain", "--untracked-files=all").strip()


def test_running_the_tool_leaves_no_file_in_the_repository(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    assert untracked(repo) == ""
    check(repo, capsys)
    assert untracked(repo) == ""  # no junit file, no __pycache__


HANG = "\n\ndef test_hangs():\n    import time\n    time.sleep(60)\n"


def test_a_test_that_hangs_is_cut_off_and_reported_as_error_hang(repo, capsys, monkeypatch):
    monkeypatch.setenv("FAIL_TO_PASS_FILE_TIMEOUT", "1")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + HANG})
    code, out = check(repo, capsys)
    assert code == 1
    assert "| `tests/test_calc.py::test_hangs` | error (hang) | error (hang) |" in out
    assert "test_good` | failed (good)" not in out  # the file ran as one run and was cut off: no verdict for the file


CHILD = ("\n\ndef test_child_outlives():\n    import os, subprocess, time\n"
         "    p = subprocess.Popen(['sleep', '777'])\n"
         "    open(os.environ['CHILD_PID_FILE'], 'a').write(str(p.pid) + '\\n')\n"
         "    time.sleep(60)\n")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def test_a_child_started_by_a_hanging_test_is_killed_with_it(repo, capsys, monkeypatch, tmp_path):
    pid_file = tmp_path / "child.pids"
    monkeypatch.setenv("CHILD_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAIL_TO_PASS_FILE_TIMEOUT", "1")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + CHILD})
    code, out = check(repo, capsys)
    assert "error (hang)" in out
    pids = [int(p) for p in pid_file.read_text().split()]
    assert pids  # the test did start its child
    try:
        until(lambda: not any(alive(p) for p in pids), "the test's child process is gone", wait_s=5)
    except AssertionError:
        pass  # the check below names the leftover pids
    leftover = [p for p in pids if alive(p)]
    for p in leftover:  # do not leave it behind if the assertion fails
        os.kill(p, signal.SIGKILL)
    assert leftover == []


@pytest.fixture
def scratch_tmp(tmp_path, monkeypatch):
    d = tmp_path / "scratch-tmp"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def xml_dirs(d):
    return sorted(p.name for p in d.iterdir() if p.name.startswith("fail-to-pass-xml-"))


def test_the_result_dir_is_removed_after_a_normal_run(repo, capsys, scratch_tmp):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    code, _ = check(repo, capsys)
    assert code == 0
    assert xml_dirs(scratch_tmp) == []


def test_the_result_dir_is_removed_when_pytest_wrote_no_result_file(repo, capsys, scratch_tmp):
    commit(repo, {"conftest.py": "import os\nos._exit(0)\n", "src/calc.py": FIXED_SRC,
                  "tests/test_calc.py": OLD_TEST + GOOD})
    code, _ = check(repo, capsys)
    assert code == 2
    assert xml_dirs(scratch_tmp) == []


def test_the_result_dir_is_removed_after_a_timeout(repo, capsys, scratch_tmp, monkeypatch):
    monkeypatch.setenv("FAIL_TO_PASS_FILE_TIMEOUT", "1")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + HANG})
    check(repo, capsys)
    assert xml_dirs(scratch_tmp) == []


def test_a_timeout_that_is_not_a_number_is_a_tool_error_with_exit_2(repo, capsys, monkeypatch):
    monkeypatch.setenv("FAIL_TO_PASS_FILE_TIMEOUT", "soon")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    code, out = check(repo, capsys)
    assert code == 2 and out == ""
    with pytest.raises(fail_to_pass.ToolError, match="FAIL_TO_PASS_FILE_TIMEOUT"):
        fail_to_pass.file_timeout()


def test_the_file_timeout_is_300_seconds_unless_the_env_var_says_otherwise(monkeypatch):
    monkeypatch.delenv("FAIL_TO_PASS_FILE_TIMEOUT", raising=False)
    assert fail_to_pass.DEFAULT_FILE_TIMEOUT == 300 and fail_to_pass.file_timeout() == 300
    monkeypatch.setenv("FAIL_TO_PASS_FILE_TIMEOUT", "7")
    assert fail_to_pass.file_timeout() == 7


@pytest.mark.parametrize("base", [("passed", ""), ("failed", "assert"), ("error", "boom"), ("import", "no module")])
def test_every_exempt_test_gets_an_exempt_line_whatever_its_base_outcome(base):
    rows = [{"id": "tests/a.py::test_x", "base": base, "head": ("passed", "")}]
    report, code = fail_to_pass.build_report("abcdef1234", rows, {"tests/a.py::test_x": "because"})
    assert "- Exempt: `tests/a.py::test_x`: because" in report
    assert code == 0 and "Suspect" not in report


def skip_on(side, name="test_maybe"):
    """A test that passes on the source it runs on, except where `side` says it is skipped."""
    when = {"both": "True", "base": "add(1, 2) != 3", "head": "add(1, 2) == 3", "never": "False"}[side]
    return (f"\n\ndef {name}():\n    import pytest\n    if {when}:\n        pytest.skip('no browser here')\n"
            "    assert add(1, 0) == 1\n")


def test_a_test_skipped_on_both_sides_is_listed_as_not_run_and_the_check_stays_green(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD + skip_on("both")})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "| `tests/test_calc.py::test_maybe` | skipped | skipped |" in out
    assert "- Not run here: `tests/test_calc.py::test_maybe`: no browser here (check that it ran in the tests job)" in out
    assert "Some cases not run here" not in out
    assert "2 tests; 1 failed on base; 0 suspect; 0 fail by import; 0 exempt; 0 fail on head; 1 not run here." in out


@pytest.mark.parametrize("side, other, row", [
    ("base", "head", "| skipped | passed |"),
    ("head", "base", "| PASSED (suspect) | skipped |"),
], ids=["on base", "on head"])
def test_a_test_skipped_on_one_side_only_is_suspect(repo, capsys, side, other, row):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + skip_on(side)})
    code, out = check(repo, capsys)
    assert code == 1, out
    assert row in out
    assert f"**Suspect:** `tests/test_calc.py::test_maybe` skipped on {side} only (no browser here)" in out
    assert "1 suspect" in out and "0 fail on head; 0 not run here." in out and "Not run here:" not in out


def test_a_test_that_fails_on_base_and_is_skipped_on_head_is_suspect(repo, capsys):
    test = ("\n\ndef test_maybe():\n    import pytest\n    if add(1, 2) == 3:\n        pytest.skip('never ran')\n"
            "    assert False\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 1, out
    assert "| failed (good) | skipped |" in out
    assert "**Suspect:** `tests/test_calc.py::test_maybe` skipped on head only (never ran)" in out
    assert "Fails on head" not in out


def test_a_test_skipped_on_base_that_fails_on_head_is_listed_once_as_failing(repo, capsys):
    test = ("\n\ndef test_maybe():\n    import pytest\n    if add(1, 2) != 3:\n        pytest.skip('old sum')\n"
            "    assert False\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 1 and "**Fails on head:** `tests/test_calc.py::test_maybe`" in out
    assert "Suspect" not in out and "0 suspect" in out


def test_a_test_that_fails_by_import_on_base_and_is_skipped_on_head_is_suspect(repo, capsys):
    test = "from calc import sub\n\n\ndef test_sub():\n    import pytest\n    pytest.skip(f'never ran {sub}')\n"
    commit(repo, {"src/calc.py": FIXED_SRC + "\n\ndef sub(a, b):\n    return a - b\n",
                  "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 1 and "**Suspect:** `tests/test_calc.py::test_sub` skipped on head only" in out
    assert "A reviewer must look" not in out and "0 fail by import" in out


def test_an_exemption_covers_a_one_sided_skip(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + skip_on("base")})
    code, out = check(repo, capsys, "fail-to-pass exempt: tests/test_calc.py::test_maybe: needs the new sum\n")
    assert code == 0, out
    assert "- Exempt: `tests/test_calc.py::test_maybe`: needs the new sum" in out


@pytest.mark.parametrize("module_skip", [
    'pytest.skip("no browser here", allow_module_level=True)',
    'pytest.importorskip("no_such_module_here", reason="no browser here")',
], ids=["skip", "importorskip"])
def test_a_module_that_skips_as_a_whole_is_not_run_here(repo, capsys, module_skip):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_browser.py":
                  f"import pytest\n\n{module_skip}\n\n\ndef test_page():\n    pass\n"})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "- Not run here: `tests/test_browser.py::test_page`: no browser here" in out


def test_a_parametrized_test_with_a_case_that_ran_is_judged_by_that_case(repo, capsys):
    test = ("\n\nimport pytest\n\n\n@pytest.mark.parametrize('b', [pytest.param(0, marks=pytest.mark.skip), 2,"
            " pytest.param(3, marks=pytest.mark.skip)], ids=['off', 'on', 'off too'])\ndef test_cases(b):\n    assert add(1, b) == 1 + b\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "| `tests/test_calc.py::test_cases` | failed (good) | passed |" in out
    assert "- Some cases not run here: `tests/test_calc.py::test_cases`: unconditional skip (check that they ran" in out


def test_a_failed_case_stays_failed_when_a_later_case_passes(repo, capsys):
    test = ("\n\nimport pytest\n\n\n@pytest.mark.parametrize('b', [2, 0], ids=['two', 'zero'])\n"
            "def test_cases(b):\n    assert add(1, b) == 1 + b\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "| `tests/test_calc.py::test_cases` | failed (good) | passed |" in out
    assert "Some cases not run here" not in out


def test_a_case_skipped_on_base_only_ran_on_head_so_it_is_not_named(repo, capsys):
    test = ("\n\nimport pytest\n\n\n@pytest.mark.parametrize('b', [2, 0], ids=['two', 'zero'])\n"
            "def test_cases(b):\n    if b == 0 and add(1, 2) != 3:\n        pytest.skip('old sum')\n"
            "    assert add(1, b) == 1 + b\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "Some cases not run here" not in out


def test_a_case_that_failed_on_base_and_is_skipped_on_head_is_named(repo, capsys):
    test = ("\n\nimport pytest\n\n\n@pytest.mark.parametrize('b', [2, 0], ids=['two', 'zero'])\n"
            "def test_cases(b):\n    if add(1, b) == 3:\n        pytest.skip('needs a browser')\n"
            "    assert add(1, b) == 1 + b\n")
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 0, out
    assert "- Some cases not run here: `tests/test_calc.py::test_cases`: needs a browser" in out


def test_an_expected_failure_ran_so_it_is_not_reported_as_skipped(repo, capsys):
    test = "\n\nimport pytest\n\n\n@pytest.mark.xfail(reason='known')\ndef test_known():\n    assert False\n"
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + test})
    code, out = check(repo, capsys)
    assert code == 1 and "| `tests/test_calc.py::test_known` | PASSED (suspect) | passed |" in out


def test_the_report_says_what_detection_does_not_see(repo, capsys):
    commit(repo, {"src/calc.py": FIXED_SRC, "tests/test_calc.py": OLD_TEST + GOOD})
    _, out = check(repo, capsys)
    assert "looks only at the test function's own code" in out
    assert "A changed fixture, `conftest.py`, helper module, module-level parametrize list" in out
    commit(repo, {"docs/a.md": "x\n"})
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "ui")
    commit(repo, {"ui/x.tsx": "x\n"})
    _, out = check(repo, capsys)
    assert "Result: exempt" in out and "UI-only" in out
