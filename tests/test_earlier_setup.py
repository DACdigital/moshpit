"""The setup command of a project and the runs of the earlier items: each run cleans the checkout, so what the setup
installed has to be put there again before it, on the branch and on main."""

import shlex

import pytest

from moshpit import sandbox, setup_guard
from moshpit.flow import checks
from tests.conftest import init_repo, run_git
from tests.flow_env import commit_in

REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
pytestmark = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))

# R-0 S1 passes with version 1 of the dependency installed in tests/, and with nothing a later version left behind
RUNNER = """out="$1"
if [ -e tests/acceptance/R-0/planted ] || [ -e tests/acceptance/planted ] || { [ "$(cat tests/deps/version 2>/dev/null)" = 1 ] && [ ! -e left.flag ]; }
then body=''; else body='<failure message="wrong version"/>'; fi
echo "<testsuite><testcase name='test_s1'>$body</testcase></testsuite>" > "$out"
[ -z "$body" ]
"""
INSTALL = "mkdir -p tests/deps && cp dependency tests/deps/version\n"
BROKEN = {"dependency": "2\n"}
TASK = "T-1"


def merge_check(tmp_path, branch: dict, main: dict | None = None, **more) -> dict:
    repo = init_repo(tmp_path / "repo")
    (repo / "tests" / "acceptance" / "R-0").mkdir(parents=True)
    commit_in(repo, {".gitignore": "tests/deps/\n*.flag\n", "dependency": "1\n", "setup.sh": INSTALL,
                     "run.sh": RUNNER, "tests/acceptance/R-0/test_it.py": ""} | (main or {}), "R-0 is built")
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    commit_in(wt, branch, "the task")
    spec = {"item": "R-0", "pid": "demo", "scenarios": [{"id": "S1", "title": "Version"}], "extra": [], "tests": None,
            "command": ["sh", "run.sh", "{results}"]}
    return checks.merged_with_main({"id": "demo", "repo_path": str(repo), "main_branch": "main"},
                                   {"id": TASK, "branch": "task/T-1", "worktree_path": str(wt)}, test=None,
                                   setup=shlex.split("sh setup.sh"), earlier=[spec], data_dir=tmp_path / "data",
                                   timeout=60, **more)


def ids(out: dict, key: str) -> list[str]:
    return [s["id"] for m in out.get(key, []) for s in m["scenarios"]]


def test_what_the_setup_installs_in_tests_is_there_for_an_earlier_item(tmp_path):
    out = merge_check(tmp_path, {"other.txt": "x\n"})
    assert out["ok"], out


@pytest.mark.parametrize("branch", [
    BROKEN,
    BROKEN | {"setup.sh": INSTALL + "[ \"$(cat dependency)\" = 1 ] || touch left.flag\n"},  # main passes bare only
], ids=["a raised dependency", "what it leaves breaks main too"])
def test_main_is_run_with_its_own_setup_so_the_break_is_the_branchs(tmp_path, branch):
    out = merge_check(tmp_path, branch)
    assert out["reason"] == "earlier_fail" and ids(out, "broke") == ["S1"] and not ids(out, "red"), out


@pytest.mark.parametrize("main, branch", [
    ({"setup.sh": "exit 3\n"}, INSTALL),  # fails on main only, where the branch's run has failed first
    (None, "[ ! -e once.flag ] || exit 3\ntouch once.flag\n" + INSTALL),  # fails from its second run on: on the branch already
], ids=["on main", "on the branch"])
def test_a_setup_that_fails_is_a_run_that_did_not_happen(tmp_path, main, branch):
    out = merge_check(tmp_path, BROKEN | {"setup.sh": branch}, main)
    assert out["reason"] == "earlier_not_run" and ids(out, "not_run") == ["S1"], out
    assert not ids(out, "red") and not ids(out, "broke")
    said = out["not_run"][0]["scenarios"][0]["message"]
    assert "not run: setup command failed (3" in said and said.startswith("on main") == bool(main), said


@pytest.mark.parametrize("wrote", ["printf 'echo \"<testsuite><testcase name=\\047test_s1\\047/></testsuite>\" "
                                   "> \"$1\"\\n' > run.sh\n", "touch tests/acceptance/R-0/planted\n",
                                   "touch tests/acceptance/planted\n"],
                         ids=["a tracked file", "a new file beside the tests", "a new file above the tests"])
def test_the_setup_of_the_branch_cannot_make_an_earlier_item_pass(tmp_path, wrote):
    out = merge_check(tmp_path, BROKEN | {"setup.sh": INSTALL + f"[ \"$(cat dependency)\" = 1 ] || {{ {wrote}}}\n"})
    assert out["reason"] == "earlier_fail" and ids(out, "broke") == ["S1"], out


def test_what_the_setup_installs_beside_the_item_folders_is_there_for_an_earlier_item(tmp_path):
    install = "mkdir -p tests/acceptance/deps && cp dependency tests/acceptance/deps/version\n"
    runner = RUNNER.replace("tests/deps/version", "tests/acceptance/deps/version")
    out = merge_check(tmp_path, {"other.txt": "x\n"}, {"setup.sh": install, "run.sh": runner})
    assert out["ok"], out


def test_a_setup_that_fails_on_main_without_the_installed_files_is_no_red_on_main(tmp_path):
    main = {"setup.sh": "[ ! -e left.flag ] || exit 0\n[ -e tests/deps/version ] || exit 3\n"}  # no bare setup
    out = merge_check(tmp_path, BROKEN | {"setup.sh": INSTALL + "touch left.flag\n"}, main)
    assert out["reason"] == "earlier_not_run" and not ids(out, "red"), out
    assert out["not_run"][0]["scenarios"][0]["message"].startswith("on main not run: "), out


def test_no_setup_starts_when_the_time_of_the_earlier_items_is_used_up(tmp_path):
    out = merge_check(tmp_path, {"setup.sh": "[ ! -e once.flag ] || exit 3\ntouch once.flag\n" + INSTALL},
                      earlier_limit=0)
    assert out["reason"] == "earlier_not_run", out
    assert "setup" not in out["not_run"][0]["scenarios"][0]["message"]
