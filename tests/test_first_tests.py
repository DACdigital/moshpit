"""The test run of an attached project on main, before its first task: only the commands a person accepted run, in a
fresh checkout of one commit, and what comes back is stored for the page. Real bubblewrap and kernel; no network."""

import subprocess
import threading
from pathlib import Path

import pytest

from moshpit import sandbox, setup_guard
from moshpit.flow import first_tests
from tests.command_store import accept as accept_all
from tests.command_store import set_command
from tests.conftest import init_repo, run_git
from tests.flow_env import make_api
from tests.test_attach_routes import attach
from tests.waiting import until

REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
pytestmark = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))

UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}  # as moshpit's own page sends it
AID = "invoice-desk"
COMMANDS = f"/v1/projects/{AID}/commands"

# One red and one green test of the person's project.
TESTS = ("import unittest\n\n\nclass Pay(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(1, 2)\n\n"
         "    def test_rounds(self):\n        pass\n")
SAYS = "import sys\nprint(sys.argv[1], open('README.md').read().strip())\nraise SystemExit(int(sys.argv[2]))\n"
INSTALL = "open('installed.txt', 'w').write('x')\n"
SLEEP_S, LIMIT_S = 60, 1  # the command would end by itself after 60 s; moshpit stops it after 1 s
JOIN_S = 120  # a run that was told to go on ends in about a second; the waiting command gives up after 60 s
# Says that it runs, then waits until the test lets it go on.
WAITS = ("import os, time\nopen('started', 'w').close()\nfor _ in range(600):\n    if os.path.exists('go'):\n        break\n"
         "    time.sleep(0.1)\n")
# Prints what unittest prints for two red tests, with the checkout folder and a home folder in the names.
NAMES = ("import os\nhome = open('README.md').read().split()[-1]\nprint(f'FAIL: t ({os.getcwd()}/m.T)')\n"
         "print(f'FAIL: u ({home}/m.T)')\nprint('Ran 2 tests in 0.001s')\nraise SystemExit(1)\n")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, accept=False)
    with client:
        yield f


@pytest.fixture
def code(tmp_path, env):
    """The person's project, attached and with its reading skipped: a project in Build with no command yet."""
    code = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    files = {"test_pay.py": TESTS, "says.py": SAYS, "install.py": INSTALL,
             "sleeps.py": f"import time\ntime.sleep({SLEEP_S})\n", "fails.py": "raise SystemExit(3)\n",
             "waits.py": WAITS, "names.py": NAMES, "long.py": "print('x' * 5000 + 'the end')\n"}
    (code / "README.md").write_text(f"hello from {Path.home()}/desk\n")
    for name, text in files.items():
        (code / name).write_text(text)
    run_git(code, "add", ".")
    run_git(code, "commit", "-q", "-m", "code")
    env.ok(attach(env.c, code), 201)
    env.ok(env.c.post(f"/v1/attach/{AID}/skip"), 201)
    return code


def name(f, code, **lines):
    """The project names these commands on main and a sync reads them. Returns the commit."""
    path = code / ".moshpit" / "project.yaml"
    kept = [line for line in path.read_text().splitlines() if not line.startswith(("test_command:", "setup_command:"))]
    path.write_text("\n".join(kept + [f"{k}_command: {v}" for k, v in lines.items()]) + "\n")
    run_git(code, "commit", "-q", "-am", "commands")
    f.ok(f.c.post(f"/v1/projects/{AID}/sync"))
    return run_git(code, "rev-parse", "HEAD").strip()


def accept(f, name):
    [offer] = [p for p in f.ok(f.c.get(COMMANDS, headers=UI))["proposals"] if p["name"] == name]
    f.ok(f.c.post(f"{COMMANDS}/adopt", json={"name": name, "sha256": offer["sha256"]}, headers=UI))


def shown(f):
    return f.ok(f.c.get(f"/v1/attach/{AID}"))["first_tests"]


def test_nothing_runs_before_a_person_accepted_both_commands(env, code):
    commit = name(env, code, setup="python3 install.py", test="python3 says.py ran 0")
    assert shown(env) is None
    accept(env, "test")  # the setup command of the project still waits for its yes
    assert shown(env) is None
    accept(env, "setup")
    ran = shown(env)
    assert (ran["outcome"], ran["commit"], ran["command"], ran["setup"]) == (
        "green", commit, "python3 says.py ran 0", "python3 install.py")
    assert ran["red"] == [] and ran["log_tail"].strip() == "ran hello from ~/desk"  # no home folder in what is shown
    assert not list((code / ".worktrees").glob("_first-*")) and not (code / "installed.txt").exists()


def test_the_route_of_the_project_page_gives_the_stored_run(env, code):
    route = f"/v1/projects/{AID}/first-tests"
    assert env.ok(env.c.get(route)) == {"first_tests": None}
    name(env, code, test="python3 -m unittest")
    accept(env, "test")
    assert env.ok(env.c.get(route)) == {"first_tests": shown(env)} and shown(env)["outcome"] == "red"


def test_a_project_with_no_test_command_has_no_run(env, code):
    name(env, code, setup="python3 install.py")
    accept(env, "setup")
    assert shown(env) is None


def test_a_changed_command_does_not_run_before_its_own_yes(env, code):
    name(env, code, test="python3 says.py old 0")
    accept(env, "test")
    assert "old hello" in shown(env)["log_tail"]
    commit = name(env, code, setup="python3 install.py", test="python3 says.py new 0")
    assert shown(env)["command"] == "python3 says.py old 0"
    accept(env, "setup")  # a new run, and the new test command still waits
    ran = shown(env)
    assert (ran["commit"], ran["command"], ran["setup"]) == (commit, "python3 says.py old 0", "python3 install.py")
    assert "old hello" in ran["log_tail"] and "new" not in ran["log_tail"]
    accept(env, "test")
    assert shown(env)["command"] == "python3 says.py new 0" and "new hello" in shown(env)["log_tail"]


def test_the_red_tests_of_main_are_stored_by_name(env, code):
    name(env, code, test="python3 -m unittest")
    accept(env, "test")
    ran = shown(env)
    assert (ran["outcome"], ran["runner"], ran["red"]) == ("red", "unittest", ["test_pay.Pay.test_sum"])
    with env.c.app.state.flow.conn() as c:
        [row] = c.execute("SELECT action, actor_type, detail FROM audit_event WHERE action = 'ran first tests'")
    assert row["actor_type"] == "moshpit" and '"outcome": "red"' in row["detail"]


def test_a_red_run_of_another_runner_has_no_names(env, code):
    name(env, code, test="python3 says.py ran 1")
    accept(env, "test")
    ran = shown(env)
    assert (ran["outcome"], ran["runner"], ran["red"]) == ("red", None, None)


def test_the_result_is_for_the_commit_main_had_and_not_for_the_folder(env, code):
    commit = name(env, code, test="python3 says.py ran 0")
    (code / "README.md").write_text("not committed\n")
    accept(env, "test")
    (code / "later.txt").write_text("x\n")
    run_git(code, "add", "later.txt")
    run_git(code, "commit", "-q", "-m", "later")
    ran = shown(env)  # main went on: the stored run still names its own commit
    assert ran["commit"] == commit != run_git(code, "rev-parse", "HEAD").strip()
    assert "ran hello" in ran["log_tail"]


def test_a_run_without_a_sandbox_is_not_run(env, code, monkeypatch):
    name(env, code, test="python3 says.py ran 0")
    monkeypatch.setattr(sandbox, "available", lambda: (False, "no sandbox on this computer"))
    accept(env, "test")
    ran = shown(env)
    assert (ran["outcome"], ran["reason"], ran["red"], ran["log_tail"]) == (
        "not_run", "no sandbox on this computer", None, "")


def test_a_run_that_hits_the_time_limit_is_not_run(env, code):
    commit = name(env, code, test="python3 sleeps.py")
    app = env.c.app.state
    ran = first_tests.run(app.db_path, app.bus, app.runs.data_dir, AID, timeout=LIMIT_S)
    assert ran is None  # not accepted: nothing ran
    with app.flow.conn() as c:
        accept_all(c, AID)
    ran = first_tests.run(app.db_path, app.bus, app.runs.data_dir, AID, timeout=LIMIT_S)
    assert (ran["outcome"], ran["reason"], ran["commit"], ran["red"]) == (
        "not_run", f"timed out after {LIMIT_S}s", commit, None)
    assert shown(env) == ran


def test_a_failed_setup_is_not_run_although_the_tests_would_pass(env, code):
    name(env, code, setup="python3 fails.py", test="python3 says.py ran 0")
    accept(env, "setup")
    accept(env, "test")
    ran = shown(env)
    assert ran["outcome"] == "not_run" and ran["reason"].startswith("setup command failed (3")
    assert "ran hello" not in ran["log_tail"]


@pytest.mark.parametrize("kind", ["a link", "a file"])
def test_a_worktree_folder_that_is_not_a_plain_folder_is_not_run(env, code, tmp_path, kind):
    name(env, code, test="python3 says.py ran 0")
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "a link":
        (code / ".worktrees").symlink_to(outside)
    else:
        (code / ".worktrees").write_text("a file where the checkouts go\n")
    accept(env, "test")
    ran = shown(env)
    assert (ran["outcome"], ran["reason"], ran["log_tail"]) == (
        "not_run", "the worktree folder of the project is not a plain folder", "")
    assert list(outside.iterdir()) == []


def test_a_run_whose_command_was_taken_back_meanwhile_stores_nothing(env, code):
    name(env, code, test="python3 waits.py")
    app, out = env.c.app.state, []
    with app.flow.conn() as c:
        accept_all(c, AID)
    run = threading.Thread(target=lambda: out.append(first_tests.run(app.db_path, app.bus, app.runs.data_dir, AID)))
    run.start()
    started = until(lambda: next(iter((code / ".worktrees").glob("_first-*/started")), None), "the test command runs")
    assert ".worktrees" not in run_git(code, "status", "--porcelain")  # the person's status does not show the checkout
    env.ok(env.c.post(f"{COMMANDS}/remove", json={"name": "test"}, headers=UI))
    (started.parent / "go").write_text("")
    run.join(JOIN_S)
    assert not run.is_alive() and out == [None] and shown(env) is None


def test_a_project_whose_main_branch_is_gone_has_no_run(env, code):
    name(env, code, test="python3 says.py ran 0")
    run_git(code, "checkout", "-q", "-b", "other")
    run_git(code, "branch", "-q", "-D", "main")
    accept(env, "test")
    with env.c.app.state.flow.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM first_test_run").fetchone()[0] == 0


def test_a_commit_of_main_that_cannot_be_checked_out_is_not_run(env, code):
    name(env, code, test="python3 says.py ran 0")
    # main now points at a commit whose files are not in the repository
    text = f"tree {'1' * 40}\nauthor A <a@example.com> 0 +0000\ncommitter A <a@example.com> 0 +0000\n\nno files\n"
    broken = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=code, input=text, text=True,
                            capture_output=True, check=True).stdout.strip()
    run_git(code, "update-ref", "refs/heads/main", broken)
    accept(env, "test")
    with env.c.app.state.flow.conn() as c:
        ran = first_tests.view(c, AID)
    assert (ran["outcome"], ran["reason"], ran["commit"], ran["log_tail"]) == (
        "not_run", "git could not make a checkout of main", broken, "")
    assert not list((code / ".worktrees").glob("_first-*"))


def test_only_the_end_of_a_long_output_is_stored(env, code):
    name(env, code, test="python3 long.py")
    accept(env, "test")
    tail = shown(env)["log_tail"]
    assert len(tail) == 4000 and tail.endswith("the end\n")


def test_the_names_show_no_home_folder_and_no_checkout_folder(env, code):
    name(env, code, test="python3 names.py")
    accept(env, "test")
    assert shown(env)["red"] == ["./m.T.t", "~/desk/m.T.u"]


def test_a_project_that_was_not_attached_gets_no_such_run(env):
    env.ok(env.c.post("/v1/projects", json={"name": "Demo", "repo_path": str(env.repo)}), 201)
    app = env.c.app.state
    with app.flow.conn() as c:
        accept_all(c, "demo")
        set_command(c, "test", "python3 -c pass")
    assert first_tests.run(app.db_path, app.bus, app.runs.data_dir, "demo") is None
