"""The nightly guard check: which merged commits of main to check, in how many jobs, and the one list to work off."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from tests.conftest import run_git
from tools import guard_nightly

LONG_AGO = "2001-01-01T00:00:00Z"


def commit(repo: Path, subject: str, source: str, date: str = "", name: str = "src/calc.py") -> str:
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(source, encoding="utf-8")
    run_git(repo, "add", ".")
    env = {**os.environ, "GIT_COMMITTER_DATE": date} if date else None
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", subject],
                   env=env, check=True)
    return run_git(repo, "rev-parse", "HEAD")


def guards(n: int, extra: str = "") -> str:
    return "def f(a):\n" + "    assert a\n" * n + extra


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    return repo


def fake_gh(tmp_path, monkeypatch, body: str) -> None:
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    program.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/gh.log"\n{body}\n', encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_REPO", "owner/name")


def artifact(sha: str, created: str, branch: str = "main", fork: bool = False) -> dict:
    return {"created_at": created, "workflow_run": {
        "head_sha": sha, "head_branch": branch, "repository_id": 1, "head_repository_id": 2 if fork else 1}}


def plan(repo, capsys, *args: str) -> dict:
    capsys.readouterr()
    assert guard_nightly.main(["plan", "--repo", str(repo), *args]) == 0
    out = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    return {**out, "matrix": json.loads(out["matrix"]), "over": json.loads(out["over"])}


def test_the_plan_has_a_job_for_each_commit_that_added_a_guard_and_splits_a_large_one(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    small = commit(repo, "Merge pull request #7 from o/a", guards(2))
    commit(repo, "no guard", guards(2, "    return a\n"))
    large = commit(repo, "a direct push", guards(2 + 5, "    return a\n"))

    made = plan(repo, capsys, "--base", base)

    assert made["matrix"] == [{"commit": small, "pr": "7", "part": 1, "of": 1}] + [
        {"commit": large, "pr": "", "part": k, "of": 3} for k in (1, 2, 3)]  # two guards a job
    assert made["count"] == "4" and made["over"] == [] and made["base"] == base
    assert len(run_git(repo, "worktree", "list").splitlines()) == 1  # the scratch checkout is gone


def test_a_merge_commit_counts_the_guards_its_branch_brought_in(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    run_git(repo, "switch", "-q", "-c", "work")
    commit(repo, "on the branch", guards(1))
    run_git(repo, "switch", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #9 from o/work", "work")
    merged = run_git(repo, "rev-parse", "HEAD")

    assert plan(repo, capsys, "--base", base)["matrix"] == [{"commit": merged, "pr": "9", "part": 1, "of": 1}]


def test_a_file_that_does_not_parse_still_reaches_a_job_which_says_so(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    broken = commit(repo, "broken", "def f(:\n")

    assert [j["commit"] for j in plan(repo, capsys, "--base", base)["matrix"]] == [broken]


def test_jobs_over_the_matrix_limit_are_named_and_not_dropped(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    huge = commit(repo, "Merge pull request #3 from o/huge", guards(2 * 256 + 1))

    made = plan(repo, capsys, "--base", base)

    assert len(made["matrix"]) == 256 and made["over"] == [{"commit": huge, "pr": "3", "part": 257, "of": 257}]


def test_without_a_base_the_plan_goes_on_from_the_last_list_of_main(repo, tmp_path, capsys, monkeypatch):
    first = commit(repo, "base", guards(0, "    return a\n"))
    listed = commit(repo, "listed last night", guards(1))
    new = commit(repo, "new", guards(2))
    found = [artifact(first, "2030-01-01T00:00:00Z"), artifact(listed, "2030-01-02T00:00:00Z"),
             artifact(new, "2030-01-03T00:00:00Z", branch="other"), artifact(new, "2030-01-04T00:00:00Z", fork=True)]
    fake_gh(tmp_path, monkeypatch, f"cat <<'END'\n{json.dumps({'artifacts': found})}\nEND")

    made = plan(repo, capsys)

    assert made["base"] == listed and [j["commit"] for j in made["matrix"]] == [new]
    assert "repos/owner/name/actions/artifacts?name=guard-mutation-list&" in (tmp_path / "gh.log").read_text()


def test_the_first_run_takes_the_last_day_of_main(repo, tmp_path, capsys, monkeypatch):
    old = commit(repo, "old", guards(0, "    return a\n"), date=LONG_AGO)
    today = commit(repo, "today", guards(1))
    fake_gh(tmp_path, monkeypatch, "echo '{\"artifacts\": []}'")

    made = plan(repo, capsys)

    assert made["base"] == old and [j["commit"] for j in made["matrix"]] == [today]


def test_a_first_run_on_a_history_younger_than_a_day_asks_for_a_base(repo, tmp_path, capsys, monkeypatch):
    commit(repo, "today", guards(1))
    fake_gh(tmp_path, monkeypatch, "echo '{\"artifacts\": []}'")

    assert guard_nightly.main(["plan", "--repo", str(repo)]) == 2
    assert "give --base" in capsys.readouterr().err


@pytest.mark.parametrize("answer", ["exit 1", "echo not json"], ids=["gh fails", "gh says something else"])
def test_no_answer_about_the_last_list_stops_the_plan(repo, tmp_path, capsys, monkeypatch, answer):
    commit(repo, "old", guards(0, "    return a\n"), date=LONG_AGO)
    commit(repo, "today", guards(1))
    fake_gh(tmp_path, monkeypatch, answer)  # a narrower range would skip commits for good

    assert guard_nightly.main(["plan", "--repo", str(repo)]) == 2
    assert "matrix=" not in capsys.readouterr().out


@pytest.mark.parametrize("base", ["no-such-ref", "--all"])
def test_a_base_that_is_no_commit_stops_the_plan(repo, capsys, base):
    commit(repo, "base", guards(1))

    assert guard_nightly.main(["plan", "--repo", str(repo), f"--base={base}"]) == 2


JOB_A = {"commit": "a" * 40, "pr": "7", "part": 1, "of": 1}
JOB_B = {"commit": "b" * 40, "pr": "", "part": 2, "of": 3}
PASSED = "guard-mutation: PASS 1 caught\n"


def the_list(tmp_path, monkeypatch, reports: dict[tuple[str, int], str], jobs=(JOB_A, JOB_B), over=()) -> tuple[int, str]:
    for (sha, part), text in reports.items():
        folder = tmp_path / "reports" / f"guard-mutation-part-{sha}-{part}"
        folder.mkdir(parents=True)
        (folder / "guard.txt").write_text(text, encoding="utf-8")
    monkeypatch.setenv("PLAN", json.dumps(list(jobs)))
    monkeypatch.setenv("OVER", json.dumps(list(over)))
    code = guard_nightly.main(["list", "--reports", str(tmp_path / "reports"), "--out", str(tmp_path / "list.md")])
    return code, (tmp_path / "list.md").read_text(encoding="utf-8")


def items(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("- ")]


def test_the_list_is_empty_when_every_job_passed(tmp_path, monkeypatch):
    code, text = the_list(tmp_path, monkeypatch, {("a" * 40, 1): PASSED, ("b" * 40, 2): PASSED})

    assert code == 0 and items(text) == [] and "Nothing to do" in text


def test_the_list_names_what_survived_and_what_was_not_checked_with_its_commit(tmp_path, monkeypatch):
    report = ("guard-mutation: base x\n"
              "guard-mutation: caught src/a.py:1 `assert a`\n"
              "guard-mutation: SURVIVED src/a.py:2 `assert b`: no related test fails without it\n"
              "settled: SURVIVED src/a.py:2, 1 s, 1 tests\n"
              "guard-mutation: exempt src/a.py:3 `assert c`: reason\n"
              "guard-mutation: NO TEST src/a.py:4 `assert d`: no related test file\n"
              "guard-mutation: FAIL 1 caught, 1 exempt, 2 survived, 0 not checked\n")
    other = ("guard-mutation: cannot mutate src/b.py: does not parse\n"
             "guard-mutation: not checked (time cap) src/b.py:9 `raise X`\n"
             "guard-mutation: INCOMPLETE 0 caught\n")

    code, text = the_list(tmp_path, monkeypatch, {("a" * 40, 1): report, ("b" * 40, 2): other})

    assert code == 1 and items(text) == [
        "- aaaaaaaaa (#7): SURVIVED src/a.py:2 `assert b`: no related test fails without it",
        "- aaaaaaaaa (#7): NO TEST src/a.py:4 `assert d`: no related test file",
        "- bbbbbbbbb: cannot mutate src/b.py: does not parse",
        "- bbbbbbbbb: not checked (time cap) src/b.py:9 `raise X`"]


@pytest.mark.parametrize(("report", "says"), [
    (None, "not checked, part 1 of 1: no report"),
    ("", "not checked, part 1 of 1: the report ends without a result"),
    ("guard-mutation: gh pr view failed; no exemptions can be read\n",
     "not checked, part 1 of 1: the report ends without a result (gh pr view failed; no exemptions can be read)"),
    ("guard-mutation: caught src/a.py:1 `assert a`\n",
     "not checked, part 1 of 1: the report ends without a result (caught src/a.py:1 `assert a`)"),
], ids=["no report", "an empty one", "the tool stopped", "cut off"])
def test_a_job_that_did_not_end_is_on_the_list(tmp_path, monkeypatch, report, says):
    code, text = the_list(tmp_path, monkeypatch, {} if report is None else {("a" * 40, 1): report}, jobs=[JOB_A])

    assert code == 1 and items(text) == [f"- aaaaaaaaa (#7): {says}"]


def test_the_jobs_that_were_never_started_are_on_the_list(tmp_path, monkeypatch):
    code, text = the_list(tmp_path, monkeypatch, {}, jobs=[], over=[JOB_B])

    assert code == 1 and items(text) == ["- bbbbbbbbb: not checked, part 2 of 3: over the limit of 256 jobs"]
