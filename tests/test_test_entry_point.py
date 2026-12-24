"""The single test entry point: per-test timeout, the version header, and scripts/test.sh."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests import conftest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "test.sh"


def _fake_tool(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.parametrize("workers", ["0", "2"])  # the signal method must also work inside an xdist worker
def test_a_test_that_sleeps_forever_is_ended_by_the_timeout_as_one_failed_test(tmp_path, workers):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_hang.py").write_text(
        "import time\n\n\ndef test_hangs():\n    time.sleep(3600)\n\n\ndef test_after():\n    assert True\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", workers, "--timeout=2", "--timeout-method=signal",
         "--rootdir", str(tmp_path), str(tmp_path / "test_hang.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Timeout" in proc.stdout
    assert "1 failed, 1 passed" in proc.stdout  # the run went on with the next test


def test_workers_find_a_test_given_by_a_relative_path_with_the_git_isolation_plugin(tmp_path):
    # The controller used to move into the scratch cwd before it started the workers, so they found no test.
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_one.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "MOSHPIT_GUARDED_GIT_CONFIG": str(tmp_path / "no-such-config")}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "tests.git_isolation", "-n", "2",
         "test_one.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False, env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


def test_the_repo_sets_a_120_second_signal_timeout_for_a_bare_pytest(pytestconfig):
    assert pytestconfig.getini("timeout") == "120"
    assert pytestconfig.getini("timeout_method") == "signal"


def test_the_header_names_each_tool_version(tmp_path, monkeypatch):
    _fake_tool(tmp_path, "git", 'echo "git version 9.9.9"')
    _fake_tool(tmp_path, "bwrap", 'echo "bubblewrap 8.8.8"')
    _fake_tool(tmp_path, "google-chrome", 'echo "Google Chrome 7.7.7"')
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "\n".join(conftest.pytest_report_header(config=None))
    assert "git: git version 9.9.9" in text
    assert "bwrap: bubblewrap 8.8.8" in text
    assert "chrome: Google Chrome 7.7.7" in text


def test_the_header_says_not_found_for_a_missing_tool_and_never_fails(tmp_path, monkeypatch):
    _fake_tool(tmp_path, "git", "exit 3")
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "\n".join(conftest.pytest_report_header(config=None))
    assert "bwrap: not found" in text
    assert "chrome: not found" in text
    assert "git: not found" in text  # a tool that fails its --version counts as unusable, not as a crash


def test_the_header_does_not_wait_for_a_tool_that_hangs(tmp_path, monkeypatch):
    _fake_tool(tmp_path, "git", "exec sleep 30")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(conftest, "VERSION_TIMEOUT", 0.5)
    text = "\n".join(conftest.pytest_report_header(config=None))
    assert "git: not found" in text


def test_test_sh_is_executable_and_parses_as_bash():
    assert os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, check=False).returncode == 0


def _run_script(tmp_path, monkeypatch, *args, scope_works=True, extra_env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "log"
    _fake_tool(bin_dir, "uv", f'echo "uv $*" >> "{log}"')
    if scope_works:
        _fake_tool(bin_dir, "systemd-run", f'echo "systemd-run $*" >> "{log}"\n'
                   'while [ "$1" != "--" ] && [ $# -gt 0 ]; do shift; done\n[ "${1:-}" = "--" ] && shift\nexec "$@"')
    else:
        _fake_tool(bin_dir, "systemd-run", "exit 1")
    plain = tmp_path / "plain-cgroup"  # the real cgroup may itself be a scope (tests run under test.sh)
    plain.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/term.service\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("TEST_SH_IN_SCOPE", "TEST_SH_WORKERS")}
    env.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "TEST_SH_CGROUP_FILE": str(plain), **(extra_env or {})})
    proc = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60,
                          check=False, cwd=tmp_path)
    return proc, (log.read_text(encoding="utf-8") if log.exists() else "")


def test_test_sh_runs_pytest_with_timeout_and_durations_and_passes_extra_args(tmp_path, monkeypatch):
    proc, log = _run_script(tmp_path, monkeypatch, "tests/test_x.py", "-k", "y")
    assert proc.returncode == 0, proc.stderr
    assert "uv run pytest --timeout=120 --durations=25 -n 0 --basetemp=" in log
    assert log.splitlines()[-1].endswith("/pt tests/test_x.py -k y")


def test_test_sh_runs_one_process_unless_workers_are_asked_for(tmp_path, monkeypatch):
    _, log = _run_script(tmp_path, monkeypatch, "-k", "y")
    assert "--durations=25 -n 0 --basetemp=" in log.splitlines()[-1]
    other = tmp_path / "w"
    other.mkdir()
    _, log = _run_script(other, monkeypatch, extra_env={"TEST_SH_WORKERS": "4"})
    assert "--durations=25 -n 4 --basetemp=" in log.splitlines()[-1]


def test_a_worker_count_from_the_caller_wins_over_the_default(tmp_path, monkeypatch):
    for index, args in enumerate((["-n", "0"], ["-n0"], ["--numprocesses=2"], ["-n=3"])):
        directory = tmp_path / str(index)
        directory.mkdir()
        _, log = _run_script(directory, monkeypatch, *args)
        words = log.splitlines()[-1].split()
        assert "-n" not in words or words[words.index("-n") + 1] == args[-1], args
        assert sum(w.startswith(("-n", "--numprocesses")) for w in words) == 1, args


def test_test_sh_wraps_the_run_in_a_6g_scope_when_systemd_run_works(tmp_path, monkeypatch):
    proc, log = _run_script(tmp_path, monkeypatch, "-k", "y")
    assert proc.returncode == 0, proc.stderr
    assert "--user --scope -p MemoryMax=6G -p OOMPolicy=continue --" in log


def test_test_sh_runs_directly_when_systemd_run_is_not_usable(tmp_path, monkeypatch):
    proc, log = _run_script(tmp_path, monkeypatch, scope_works=False)
    assert proc.returncode == 0, proc.stderr
    assert "MemoryMax" not in log
    assert "uv run pytest --timeout=120" in log


def test_test_sh_does_not_open_a_second_scope_inside_a_scope(tmp_path, monkeypatch):
    proc, log = _run_script(tmp_path, monkeypatch, extra_env={"TEST_SH_IN_SCOPE": "1"})
    assert proc.returncode == 0, proc.stderr
    assert "MemoryMax" not in log


def _cgroup_file(tmp_path, line):
    path = tmp_path / "cgroup"
    path.write_text(line + "\n", encoding="utf-8")
    return {"TEST_SH_CGROUP_FILE": str(path)}


_SLICE = "/user.slice/user-1000.slice/user@1000.service/app.slice"
_GIB = 1024**3


def _mode_in_cgroup(tmp_path, monkeypatch, leaf, memory_max, extra_env=None):
    """Run test.sh with a fake cgroup file and a fake cgroup root holding `memory_max` (None: no file)."""
    root = tmp_path / "cgroot"
    cgdir = root / f"{_SLICE}/{leaf}".lstrip("/")
    cgdir.mkdir(parents=True)
    if memory_max is not None:
        (cgdir / "memory.max").write_text(f"{memory_max}\n", encoding="utf-8")
    env = {**_cgroup_file(tmp_path, f"0::{_SLICE}/{leaf}"), "TEST_SH_CGROUP_ROOT": str(root), **(extra_env or {})}
    proc, log = _run_script(tmp_path, monkeypatch, extra_env=env)
    assert proc.returncode == 0, proc.stderr
    return proc.stderr, log


def test_a_tmux_scope_with_no_memory_cap_still_gets_the_6g_scope(tmp_path, monkeypatch):
    stderr, log = _mode_in_cgroup(tmp_path, monkeypatch, "tmux-spawn-x.scope", "max")
    assert "test.sh: scope" in stderr
    assert "MemoryMax=6G" in log


def test_a_vscode_scope_with_no_memory_cap_still_gets_the_6g_scope(tmp_path, monkeypatch):
    stderr, _ = _mode_in_cgroup(tmp_path, monkeypatch, "app-code-x.scope", "max")
    assert "test.sh: scope" in stderr


def test_a_run_scope_capped_at_6g_is_already_capped(tmp_path, monkeypatch):
    stderr, log = _mode_in_cgroup(tmp_path, monkeypatch, "run-r1.scope", 6 * _GIB)
    assert "test.sh: direct" in stderr
    assert "MemoryMax" not in log


def test_a_run_scope_with_a_larger_cap_still_gets_the_6g_scope(tmp_path, monkeypatch):
    stderr, _ = _mode_in_cgroup(tmp_path, monkeypatch, "run-r1.scope", 20 * _GIB)
    assert "test.sh: scope" in stderr


def test_test_sh_in_scope_variable_means_already_capped_whatever_the_cgroup_says(tmp_path, monkeypatch):
    stderr, _ = _mode_in_cgroup(tmp_path, monkeypatch, "tmux-spawn-x.scope", "max", {"TEST_SH_IN_SCOPE": "1"})
    assert "test.sh: direct" in stderr


def test_a_missing_memory_max_file_means_not_capped(tmp_path, monkeypatch):
    stderr, _ = _mode_in_cgroup(tmp_path, monkeypatch, "run-r1.scope", None)
    assert "test.sh: scope" in stderr


def test_test_sh_still_opens_a_scope_from_a_plain_session_cgroup(tmp_path, monkeypatch):
    line = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-term-1.service"
    proc, log = _run_script(tmp_path, monkeypatch, extra_env=_cgroup_file(tmp_path, line))
    assert proc.returncode == 0, proc.stderr
    assert "MemoryMax=6G" in log
    assert "test.sh: scope" in proc.stderr


def test_test_sh_says_which_mode_it_chose_on_stderr(tmp_path, monkeypatch):
    proc, _ = _run_script(tmp_path, monkeypatch, scope_works=False)
    assert proc.stderr.count("test.sh: direct") == 1


def test_test_sh_ends_the_whole_run_at_the_overall_limit(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_tool(bin_dir, "uv", "exec sleep 30")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TEST_SH_TIMEOUT": "1", "TEST_SH_IN_SCOPE": "1"}
    proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=20, check=False)
    assert proc.returncode == 124


def _wrapped(tmp_path, monkeypatch, body, *args, scope_works=True, extra_env=None):
    """Run `test.sh --wrap CHILD ARGS` where CHILD is a shell script made from `body`."""
    child = tmp_path / "child.sh"
    child.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    child.chmod(child.stat().st_mode | stat.S_IXUSR)
    return _run_script(tmp_path, monkeypatch, "--wrap", str(child), *args, scope_works=scope_works,
                       extra_env={"CHILD_OUT": str(tmp_path / "out"), **(extra_env or {})})


@pytest.mark.parametrize("scope_works", [True, False])
def test_wrap_passes_the_exit_code_of_the_command_through(tmp_path, monkeypatch, scope_works):
    proc, log = _wrapped(tmp_path, monkeypatch, "exit 7", scope_works=scope_works)
    assert proc.returncode == 7, proc.stderr
    assert "uv run pytest" not in log  # the wrapped command replaces pytest, nothing is added to it


@pytest.mark.parametrize("scope_works", [True, False])
def test_wrap_hands_arguments_with_spaces_and_quotes_over_unchanged(tmp_path, monkeypatch, scope_works):
    args = ["a b", "it's", 'say "hi"', "", "$HOME", "*", "-n", "tab\there"]
    proc, _ = _wrapped(tmp_path, monkeypatch, 'printf "%s\\n" "$@" > "$CHILD_OUT"', *args, scope_works=scope_works)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "out").read_text(encoding="utf-8").split("\n")[:-1] == args


def test_wrap_does_not_open_a_second_scope_for_a_command_that_calls_it_again(tmp_path, monkeypatch):
    inner = f'bash "{SCRIPT}" --wrap true'
    proc, log = _wrapped(tmp_path, monkeypatch, inner)
    assert proc.returncode == 0, proc.stderr
    assert log.count("MemoryMax=6G") == 1  # the probe `systemd-run -- true` is not a scope


def test_wrap_keeps_test_sh_in_scope_for_the_command(tmp_path, monkeypatch):
    proc, _ = _wrapped(tmp_path, monkeypatch, 'echo "${TEST_SH_IN_SCOPE:-unset}" > "$CHILD_OUT"')
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "out").read_text(encoding="utf-8").strip() == "1"  # set by the scope it opened
    other = tmp_path / "direct"
    other.mkdir()
    proc, _ = _wrapped(other, monkeypatch, 'echo "${TEST_SH_IN_SCOPE:-unset}" > "$CHILD_OUT"',
                       extra_env={"TEST_SH_IN_SCOPE": "1"})
    assert (other / "out").read_text(encoding="utf-8").strip() == "1"  # the caller's value is kept
