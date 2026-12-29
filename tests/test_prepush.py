"""scripts/prepush.sh on a throw-away repo with fake uv, gh and check scripts: paths, scope, temp base, result line."""

import fcntl
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    """A repo with the real prepush.sh, test.sh and select_tests.py; every other command is a logging stub."""
    repo = tmp_path / "r"
    (repo / "scripts").mkdir(parents=True)
    for name in ("prepush.sh", "test.sh"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "tools").mkdir()
    for name in ("select_tests.py", "tmpfolder.py"):
        shutil.copy(ROOT / "tools" / name, repo / "tools" / name)
    for name in ("check-tracker-ids.sh", "check-git-config.sh", "check-safe-reads.sh"):
        _exe(repo / "scripts" / name, "exit 0")
    _exe(repo / "scripts" / "fail-to-pass.sh", 'echo "fail-to-pass $*" >> "$FAKE_LOG"')
    (repo / "tools" / "check_schema_versions.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    for rel, text in (("ui/app.tsx", "x\n"), ("docs/a.md", "a\n"), ("tests/test_a.py", "def test_a():\n    pass\n")):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    _exe(bin_dir / "uv", 'echo "uv $*" >> "$FAKE_LOG"')
    _exe(bin_dir / "gh", "exit 1")  # no PR for the branch
    _exe(bin_dir / "systemd-run",
         'echo "systemd-run $*" >> "$FAKE_LOG"\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"')
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _commit(repo: Path, rel: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


def _run(repo: Path, tmp_path: Path, *, cwd: str = ".", script: str = "scripts/prepush.sh", env: dict | None = None,
         args: tuple[str, ...] = ()):
    plain = tmp_path / "plain-cgroup"
    plain.write_text("0::/user.slice/app.slice/term.service\n", encoding="utf-8")
    drop = ("TEST_SH_IN_SCOPE", "PREPUSH_WRAPPED", "PR_BODY_FILE", "PREPUSH_BASE", "TMPDIR",
            "TEST_SH_WORKERS", "TEST_SH_TIMEOUT", "PYTEST_ADDOPTS",  # an outer run (CI, --ci-set) sets these
            "PYTHONPATH")  # CI sets it to the checkout, and then `-m tools.ci_select` finds that tools/, not the stub
    base = {k: v for k, v in os.environ.items() if k not in drop}
    base.update({"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_LOG": str(tmp_path / "log"),
                 "TEST_SH_CGROUP_FILE": str(plain), **(env or {})})
    proc = subprocess.run([script, *args], cwd=repo / cwd, capture_output=True, text=True, env=base, timeout=60,
                          check=False)
    log = tmp_path / "log"
    return proc, (log.read_text(encoding="utf-8") if log.exists() else "")


@pytest.mark.parametrize("cwd,script", [(".", "scripts/prepush.sh"), ("ui", "../scripts/prepush.sh"),
                                        ("tools", "../scripts/prepush.sh"), ("docs", "../scripts/prepush.sh")])
def test_prepush_runs_from_any_directory_with_a_relative_path(fake, tmp_path, cwd, script):
    _commit(fake, "tests/test_a.py")
    proc, log = _run(fake, tmp_path, cwd=cwd, script=script)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "uv run pytest" in log
    assert "tests/test_a.py" in log


def test_prepush_started_through_a_symlink_resolves_to_the_real_repo_root(fake, tmp_path):
    # the repo is reached through a symlinked directory; the start path must resolve to the real repo, not the link
    _commit(fake, "tests/test_a.py")
    link = tmp_path / "link"
    link.symlink_to(fake, target_is_directory=True)
    proc, log = _run(fake, tmp_path, script=str(link / "scripts" / "prepush.sh"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "uv run pytest" in log
    # the wrapped script is the real repo's file, so no symlinked start path is carried into the run
    assert str(link) not in log
    assert str(fake / "scripts" / "prepush.sh") in log


@pytest.mark.parametrize("changed,expect", [
    (["tests/test_a.py"], "prepush: 1 related test file:"),
    (["tests/test_a.py", "tests/test_b.py"], "prepush: 2 related test files:"),
], ids=["one test", "two tests"])
def test_the_related_test_count_line_is_singular_or_plural(fake, tmp_path, changed, expect):
    # the count line reads "1 related test file:" for one test and "N related test files:" for many
    for rel in changed:
        _commit(fake, rel)
    proc, _ = _run(fake, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert expect in proc.stdout.splitlines()


def test_an_inherited_prepush_wrapped_does_not_skip_the_scope(fake, tmp_path):
    _commit(fake, "tests/test_a.py")
    proc, log = _run(fake, tmp_path, env={"PREPUSH_WRAPPED": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # prepush itself runs inside the scope, although the variable came from outside
    assert any("MemoryMax=6G" in line and "prepush.sh" in line for line in log.splitlines()), log


def test_the_scope_is_opened_once_for_the_whole_run(fake, tmp_path):
    _commit(fake, "tests/test_a.py")
    proc, log = _run(fake, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert log.count("MemoryMax=6G") == 1  # the probe `systemd-run -- true` is not a scope


def test_the_temp_base_is_short_even_when_tmpdir_is_deep(fake, tmp_path):
    _commit(fake, "tests/test_a.py")
    deep = tmp_path / ("d" * 40) / ("e" * 40) / ("f" * 40)
    deep.mkdir(parents=True)
    short = Path(tempfile.mkdtemp(prefix="t", dir="/tmp"))  # a short disk root: tmp_path itself is long
    (tmp_path / "meminfo").write_text("MemAvailable: 1 kB\n", encoding="utf-8")
    try:
        proc, log = _run(fake, tmp_path, env={"TMPDIR": str(deep), "TEST_TMP_DISK_ROOT": str(short),
                                              "TEST_TMP_MEMINFO": str(tmp_path / "meminfo")})
    finally:
        shutil.rmtree(short)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    basetemp = next(w for w in log.split() if w.startswith("--basetemp=")).split("=", 1)[1]
    assert basetemp.startswith(str(short))
    assert len(basetemp) < 50, basetemp


def test_each_step_line_ends_with_the_time_it_started(fake, tmp_path):
    _commit(fake, "tests/test_a.py")
    proc, _ = _run(fake, tmp_path)
    steps = [line for line in proc.stdout.splitlines() if line.startswith("prepush: step ")]
    assert len(steps) > 5
    assert all(re.search(r" \(\d\d:\d\d:\d\d\)$", line) for line in steps), steps


# The last stdout line says what was not checked. (id, change, env, exact last line)
LAST_LINE = [
    ("all ran", lambda r: _commit(r, "tests/test_a.py"), {"PR_BODY_FILE": "BODY"}, "prepush: PASS"),
    ("fail-to-pass skipped", lambda r: _commit(r, "tests/test_a.py"), {}, "prepush: PASS (skipped: fail-to-pass)"),
    ("no related tests", lambda r: _commit(r, "docs/a.md"), {"PR_BODY_FILE": "BODY"},
     "prepush: PASS (skipped: no related tests)"),
    ("both skipped", lambda r: _commit(r, "docs/a.md"), {},
     "prepush: PASS (skipped: no related tests, fail-to-pass)"),
    ("unmapped files", lambda r: (_commit(r, "tests/test_a.py"), _commit(r, "ui/app.tsx")), {"PR_BODY_FILE": "BODY"},
     "prepush: PASS (unmapped: 1 file; CI covers them)"),
    ("skipped and unmapped", lambda r: _commit(r, "ui/app.tsx"), {},
     "prepush: PASS (skipped: no related tests, fail-to-pass; unmapped: 1 file; CI covers them)"),
]


@pytest.mark.parametrize("change,env,last", [c[1:] for c in LAST_LINE], ids=[c[0] for c in LAST_LINE])
def test_the_result_line_names_everything_that_was_skipped_or_unmapped(fake, tmp_path, change, env, last):
    change(fake)
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")
    env = {k: str(body) if v == "BODY" else v for k, v in env.items()}
    proc, _ = _run(fake, tmp_path, env=env, args=("--full",))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.splitlines()[-1] == last


def test_unmapped_and_dirty_files_are_listed_on_their_own_lines(fake, tmp_path):
    _commit(fake, "ui/app.tsx")
    (fake / "notes.txt").write_text("x\n", encoding="utf-8")
    proc, _ = _run(fake, tmp_path)
    lines = proc.stdout.splitlines()
    assert "prepush: unmapped: ui/app.tsx" in lines
    assert any(line.startswith("prepush: uncommitted changes included") and "notes.txt" in line for line in lines)


def test_prepush_runs_a_new_check_script_without_a_list_change(fake, tmp_path):
    _exe(fake / "scripts" / "check-new.sh", 'echo "check-new ran" >> "$FAKE_LOG"')
    _commit(fake, "tests/test_a.py")
    proc, log = _run(fake, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "check-new ran" in log


def test_prepush_fails_when_a_check_fails(fake, tmp_path):
    _exe(fake / "scripts" / "check-safe-reads.sh", "exit 1")
    proc, _ = _run(fake, tmp_path)
    assert proc.returncode == 1
    assert "prepush: FAIL at scripts/check-safe-reads.sh" in proc.stderr
    assert "PASS" not in proc.stdout


def _mutation_exit(tmp_path: Path, code: int) -> None:
    """A fake uv that ends the guard-mutation command with `code` and logs it with its arguments."""
    _exe(tmp_path / "bin" / "uv",
         f'echo "uv $*" >> "$FAKE_LOG"\ncase "$*" in *guard_mutation*) exit {code} ;; esac')


@pytest.mark.parametrize("code,ok,last", [
    (0, True, "prepush: PASS"),
    (3, True, "prepush: PASS (skipped: guard mutation incomplete)"),
    (1, False, None),
    (2, False, None),
], ids=["none survived", "incomplete", "a guard survived", "tool error"])
def test_the_guard_mutation_exit_code_decides_the_prepush_result(fake, tmp_path, code, ok, last):
    _commit(fake, "tests/test_a.py")
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")
    _mutation_exit(tmp_path, code)
    proc, log = _run(fake, tmp_path, env={"PR_BODY_FILE": str(body)}, args=("--full",))
    assert f"-m tools.guard_mutation --base origin/main --pr-body-file {body}" in log
    if ok:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert proc.stdout.splitlines()[-1] == last
    else:
        assert proc.returncode == 1
        assert "prepush: FAIL at guard mutation" in proc.stderr and "PASS" not in proc.stdout


SHORT = "prepush: PASS (short: importing tests and fail-to-pass are left to CI, guard mutation to the nightly run"


def _importer(repo: Path) -> None:
    """src/calc.py with a test of its own name, a test that only imports it, and a guard test of the repo."""
    for rel, text in (("src/calc.py", "x = 1\n"), ("tests/test_calc.py", "def test_c():\n    pass\n"),
                      ("tests/test_uses.py", "import calc\n"), ("tests/test_module_state.py", "def test_m():\n    pass\n")):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit(repo, "src/calc.py")


def _test_runs(log: str) -> str:
    return " ".join(line for line in log.splitlines() if line.startswith("uv run pytest"))


def test_the_short_run_takes_the_guard_tests_and_the_tests_of_the_touched_files(fake, tmp_path):
    _importer(fake)
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")
    proc, log = _run(fake, tmp_path, env={"PR_BODY_FILE": str(body)})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    ran = _test_runs(log)
    assert "tests/test_calc.py" in ran and "tests/test_module_state.py" in ran and "tests/test_uses.py" not in ran
    assert "uv run lint-imports" in log
    assert "fail-to-pass" not in log and "guard_mutation" not in log
    assert proc.stdout.splitlines()[-1] == SHORT + ")"


@pytest.mark.parametrize("args", [("--full",), ("--full", "origin/main"), ("origin/main", "--full")])
def test_the_full_run_adds_the_importing_tests_fail_to_pass_and_the_guard_check(fake, tmp_path, args):
    _importer(fake)
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")
    proc, log = _run(fake, tmp_path, env={"PR_BODY_FILE": str(body)}, args=args)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "tests/test_uses.py" in _test_runs(log) and "tests/test_module_state.py" in _test_runs(log)
    assert "fail-to-pass --base origin/main" in log and "tools.guard_mutation --base origin/main" in log
    assert proc.stdout.splitlines()[-1] == "prepush: PASS"


def _failing(name: str, repo: Path, tmp_path: Path) -> None:
    if name == "select tests":
        (repo / "tools" / "select_tests.py").write_text("raise SystemExit(2)\n", encoding="utf-8")
    elif name == "tests":
        _exe(tmp_path / "bin" / "uv", 'echo "uv $*" >> "$FAKE_LOG"\ncase "$*" in "run pytest"*) exit 1 ;; esac')
    else:
        _exe(repo / "scripts" / "fail-to-pass.sh", "exit 1")


@pytest.mark.parametrize(("name", "args", "with_body"), [
    ("tests", (), False), ("select tests", (), False), ("tests", ("--full",), True),
    ("fail-to-pass", ("--full",), True), ("fail-to-pass", ("--full",), False),
], ids=["red tests", "a failed selection", "red tests, full run", "fail-to-pass by body file", "fail-to-pass by PR"])
def test_a_failed_step_ends_the_run_without_a_pass(fake, tmp_path, name, args, with_body):
    _commit(fake, "tests/test_a.py")
    _failing(name, fake, tmp_path)
    if name == "fail-to-pass":
        _git(fake, "add", "-A")
        _git(fake, "commit", "-q", "-m", "stub", "--allow-empty")
    if not with_body:
        _exe(tmp_path / "bin" / "gh", "echo 7")
    body = tmp_path / "body.md"
    body.write_text("body\n", encoding="utf-8")

    proc, _ = _run(fake, tmp_path, env={"PR_BODY_FILE": str(body)} if with_body else {}, args=args)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"prepush: FAIL at {name}" in proc.stderr and "PASS" not in proc.stdout


def test_every_guard_test_the_prepush_names_exists():
    text = (ROOT / "scripts" / "prepush.sh").read_text(encoding="utf-8")
    named = re.findall(r"^  (tests/test_\w+\.py)$", text, re.M)
    assert "tests/test_process_import_guard.py" in named and "tests/test_module_state.py" in named
    assert "tests/test_forge_no_env_scan.py" in named  # reads every file of src/moshpit/integrations
    assert [n for n in named if not (ROOT / n).is_file()] == []


def test_an_unknown_flag_stops_the_run(fake, tmp_path):
    proc, log = _run(fake, tmp_path, args=("--ful",))
    assert proc.returncode == 1 and "unknown option --ful" in proc.stderr
    assert "uv " not in log


def _ci_set(fake: Path, tmp_path: Path, waiting: str, *, picked: str = "tests/test_a.py", held: int = 0,
            chooser: str = "", folder: bool = False, full: bool = False, extra: tuple[str, ...] = (),
            wait: str = "0", uncommitted: str = ""):
    """prepush --ci-set with `waiting` as gh's answer, a stub choice of tests, and `held` of the 2 slots taken.
    The uv stub logs for each slot whether it can be locked while the tests run."""
    (fake / "tools" / "ci_select.py").write_text(
        chooser or f"import os\nopen(os.environ['GITHUB_OUTPUT'], 'a').write('files={picked}\\npicked=x\\n')\n",
        encoding="utf-8")
    for rel in ("tests/test_b.py", *extra):
        _commit(fake, rel)
    if uncommitted:
        (fake / uncommitted).write_text("def test_c():\n    pass\n", encoding="utf-8")
    _exe(tmp_path / "bin" / "gh", f'case "$*" in "run list"*) echo "gh $*" >> "$FAKE_LOG"; {waiting} ;; *) exit 1 ;; esac')
    _exe(tmp_path / "bin" / "uv",
         'echo "uv $* workers=${TEST_SH_WORKERS:-} limit=${TEST_SH_TIMEOUT:-}" >> "$FAKE_LOG"\n'
         'case "$*" in "run pytest"*) for n in 1 2; do f="$XDG_RUNTIME_DIR/moshpit-ci-set-$n.lock"\n'
         '  flock -n "$f" true 2>/dev/null && echo "slot $n free" >> "$FAKE_LOG" || echo "slot $n held" >> "$FAKE_LOG"\n'
         'done ;; esac')
    slots = tmp_path / "run"
    slots.mkdir(exist_ok=True)
    if folder:
        (slots / "moshpit-ci-set-1.lock").mkdir()
    taken = [(slots / f"moshpit-ci-set-{n}.lock").open("a") for n in range(1, held + 1)]
    try:
        for f in taken:
            fcntl.flock(f, fcntl.LOCK_EX)
        args = ("--full", "--ci-set") if full else ("--ci-set",)
        proc, log = _run(fake, tmp_path, args=args,
                         env={"XDG_RUNTIME_DIR": str(slots), "PREPUSH_SLOT_WAIT": wait, "PR_BODY_FILE": "body"})
    finally:
        for f in taken:
            f.close()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (tmp_path / "slot-log").write_text("".join(f"{x}\n" for x in log.splitlines() if x.startswith("slot ")))
    return proc.stdout, next(line for line in log.splitlines() if line.startswith("uv run pytest"))


@pytest.mark.parametrize(("waiting", "held", "runs", "said"), [
    ("echo 11", 0, True, "step tests (CI set)"),
    ("echo 11", 1, True, "step tests (CI set)"),
    ("echo 11", 2, False, "no free slot"),
    ("echo 10", 0, False, "10 runs wait on GitHub (10 or fewer)"),
    ("echo 0", 0, False, "0 runs wait on GitHub"),
    ("exit 1", 0, False, "gh cannot say"),
    ("echo busy", 0, False, "gh cannot say"),
], ids=["full", "one slot taken", "both slots taken", "ten", "none", "gh fails", "gh says no number"])
def test_the_ci_set_runs_only_when_github_is_full_and_a_slot_is_free(fake, tmp_path, waiting, held, runs, said):
    out, pytest_line = _ci_set(fake, tmp_path, waiting, held=held)

    assert said in out
    assert ("workers=4" in pytest_line) is runs
    assert ("tests/test_a.py" in pytest_line) is runs  # the stub's choice; the change itself is tests/test_b.py
    assert ("tests/test_b.py" in pytest_line) is not runs
    assert "limit=3600" in pytest_line
    assert out.splitlines()[-1].startswith("prepush: PASS (CI set:" if runs else "prepush: PASS (short:")


def test_the_ci_set_is_the_whole_suite_when_ci_would_run_it(fake, tmp_path):
    _, pytest_line = _ci_set(fake, tmp_path, "echo 50", picked="")
    assert "tests/test_" not in pytest_line and "workers=4" in pytest_line


def _slots_during_the_tests(tmp_path: Path) -> list[str]:
    return (tmp_path / "slot-log").read_text().splitlines()


def test_a_ci_set_run_keeps_its_slot_while_its_tests_run_and_frees_it_after(fake, tmp_path):
    _ci_set(fake, tmp_path, "echo 11")

    assert _slots_during_the_tests(tmp_path) == ["slot 1 held", "slot 2 free"]
    with (tmp_path / "run" / "moshpit-ci-set-1.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_a_process_left_by_the_tests_does_not_keep_the_slot(fake, tmp_path):
    # with a --basetemp of the caller's, scripts/test.sh stops no leftover process
    left = tmp_path / "left.pid"
    body = f'case "$*" in "run pytest"*) setsid sleep 30 >/dev/null 2>&1 & echo $! > "{left}" ;; esac'
    (fake / "tools" / "ci_select.py").write_text("", encoding="utf-8")
    _commit(fake, "tests/test_b.py")
    _exe(tmp_path / "bin" / "gh", 'case "$*" in "run list"*) echo 11 ;; *) exit 1 ;; esac')
    _exe(tmp_path / "bin" / "uv", body)
    (tmp_path / "run").mkdir()
    try:
        proc, _ = _run(fake, tmp_path, args=("--ci-set",), env={"XDG_RUNTIME_DIR": str(tmp_path / "run"),
                                                          "PYTEST_ADDOPTS": f"--basetemp={tmp_path / 'bt'}"})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        os.kill(int(left.read_text()), 0)  # it is still there
        with (tmp_path / "run" / "moshpit-ci-set-1.lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if left.exists():
            os.kill(int(left.read_text()), signal.SIGKILL)


def test_a_slot_that_gets_free_during_the_wait_is_taken(fake, tmp_path):
    # both slots are busy at the first look (two refused calls), then free; the pause between is a stub
    calls = tmp_path / "flock-calls"
    _exe(tmp_path / "bin" / "flock",
         f'case "$1" in -n) [ $# -eq 2 ] && {{ echo x >> "{calls}"; [ "$(wc -l < "{calls}")" -gt 2 ] || exit 1; }} ;; esac\n'
         'exec /usr/bin/flock "$@"')
    _exe(tmp_path / "bin" / "sleep", 'echo "sleep $*" >> "$FAKE_LOG"')

    out, pytest_line = _ci_set(fake, tmp_path, "echo 11", wait="300")

    assert "step tests (CI set)" in out and "workers=4" in pytest_line
    assert "sleep 5" in (tmp_path / "log").read_text().splitlines()


def test_a_lock_file_that_cannot_be_opened_means_no_slot(fake, tmp_path):
    out, pytest_line = _ci_set(fake, tmp_path, "echo 11", folder=True)

    assert "no free slot" in out and "workers=4" not in pytest_line


def test_a_choice_that_fails_runs_every_test(fake, tmp_path):
    out, pytest_line = _ci_set(fake, tmp_path, "echo 11", chooser="raise SystemExit(1)\n")

    assert "tests/test_" not in pytest_line and "workers=4" in pytest_line
    assert out.splitlines()[-1].startswith("prepush: PASS (CI set:")


@pytest.mark.parametrize("full", [False, True], ids=["short", "full"])
def test_a_ci_set_run_names_and_counts_what_it_did_not_cover(fake, tmp_path, full):
    out, pytest_line = _ci_set(fake, tmp_path, "echo 11", full=full, extra=("tools/odd.txt",), uncommitted="tests/test_c.py")

    assert "tests/test_c.py" not in pytest_line
    assert "prepush: unmapped: tools/odd.txt" in out.splitlines()
    assert "prepush: uncommitted changes NOT in the CI set (1 files): tests/test_c.py" in out.splitlines()
    last = out.splitlines()[-1]
    assert "not tested: 1 uncommitted file" in last and "unmapped: 2 files" in last


def test_uncommitted_files_are_tested_when_the_ci_set_is_the_whole_suite(fake, tmp_path):
    out, _ = _ci_set(fake, tmp_path, "echo 11", picked="", uncommitted="tests/test_c.py")

    assert "uncommitted changes included (1 files): tests/test_c.py" in out
    assert "not tested" not in out.splitlines()[-1]
