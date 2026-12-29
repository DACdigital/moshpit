"""The nightly guard check of main: which guards to check in how many jobs, and the one list that carries what has no
good result from one night to the next."""

import io
import json
import os
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest

from tests.conftest import run_git
from tools import guard_nightly

LONG_AGO = "2001-01-01T00:00:00Z"


def commit(repo: Path, subject: str, source: str | bytes, date: str = "", name: str = "src/calc.py") -> str:
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_bytes(source if isinstance(source, bytes) else source.encode())
    run_git(repo, "add", ".")
    env = {**os.environ, "GIT_COMMITTER_DATE": date} if date else None
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", subject],
                   env=env, check=True)
    return run_git(repo, "rev-parse", "HEAD")


def guards(n: int, extra: str = "", start: int = 0) -> str:
    return "def f(a):\n" + "".join(f"    assert a != {i}\n" for i in range(start, start + n)) + extra


def asserts(*numbers: int) -> list[list[str]]:
    return [["src/calc.py", f"assert a != {i}"] for i in numbers]


def entry(number: int, status: str = "not checked: the job gave no result", sha: str = "a" * 40, pr: str = "7") -> dict:
    return {"commit": sha, "pr": pr, "path": "src/calc.py", "text": f"assert a != {number}", "status": status}


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    return repo


def artifact(sha: str, created: str, number: int = 1, branch: str = "main", fork: bool = False,
             expired: bool = False) -> dict:
    return {"id": number, "created_at": created, "expired": expired, "workflow_run": {
        "head_sha": sha, "head_branch": branch, "repository_id": 1, "head_repository_id": 2 if fork else 1}}


def fake_gh(tmp_path, monkeypatch, artifacts: str, state: list | None = None) -> None:
    """A gh that answers the artifact list with `artifacts` and any artifact's download with a zip of `state`."""
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    (tmp_path / "list.json").write_text(artifacts, encoding="utf-8")
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("list.md", "x\n")
        if state is not None:
            archive.writestr("state.json", json.dumps(state))
    (tmp_path / "list.zip").write_bytes(data.getvalue())
    program.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/gh.log"\ncase "$*" in *zip) cat "{tmp_path}/list.zip" ;; '
                       f'*) cat "{tmp_path}/list.json" ;; esac\n', encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_REPO", "owner/name")


def plan(repo, capsys, *args: str) -> dict:
    """The printed values, and the plan file."""
    capsys.readouterr()
    out = repo.parent / "plan.json"
    assert guard_nightly.main(["plan", "--repo", str(repo), "--out", str(out), *args]) == 0
    said = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    return {**said, "matrix": json.loads(said["matrix"]), **json.loads(out.read_text(encoding="utf-8"))}


def test_each_new_commit_with_a_guard_gets_jobs_of_two_guards(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    small = commit(repo, "Merge pull request #7 from o/a", guards(2))
    commit(repo, "no guard", guards(2, "    return a\n"))
    large = commit(repo, "a direct push", guards(7, "    return a\n"))

    made = plan(repo, capsys, "--base", base)

    assert [(j["commit"], j["pr"], j["part"], j["of"]) for j in made["jobs"]] == [
        (small, "7", 1, 1), (large, "", 1, 3), (large, "", 2, 3), (large, "", 3, 3)]
    # the guards of each part are those the tool's own --part K/N takes
    assert [j["guards"] for j in made["jobs"]] == [asserts(0, 1), asserts(2, 5), asserts(3, 6), asserts(4)]
    assert made["matrix"][0] == {"id": 0, "commit": small, "base": f"{small}^1", "pr": "7", "part": 1, "of": 1,
                                 "path": "", "text": "", "tests_of": "", "seconds": 3000,
                                 "minutes": 70}
    assert made["count"] == "4" and made["waiting"] == [] and made["base"] == base
    assert len(run_git(repo, "worktree", "list").splitlines()) == 1  # the scratch checkout is gone


def test_a_merge_commit_counts_the_guards_its_branch_brought_in(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    run_git(repo, "switch", "-q", "-c", "work")
    commit(repo, "on the branch", guards(1))
    run_git(repo, "switch", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #9 from o/work", "work")
    merged = run_git(repo, "rev-parse", "HEAD")

    job, = plan(repo, capsys, "--base", base)["jobs"]

    assert (job["commit"], job["pr"], job["guards"]) == (merged, "9", asserts(0))


def test_a_file_that_does_not_parse_still_reaches_a_job_which_says_so(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    broken = commit(repo, "broken", "def f(:\n")

    job, = plan(repo, capsys, "--base", base)["jobs"]

    assert (job["commit"], job["guards"]) == (broken, [["src/calc.py", ""]])


def test_guards_over_the_matrix_limit_wait_for_the_next_night(repo, capsys):
    base = commit(repo, "base", guards(0, "    return a\n"))
    huge = commit(repo, "Merge pull request #3 from o/huge", guards(2 * 256 + 1))

    made = plan(repo, capsys, "--base", base)

    assert len(made["jobs"]) == 256
    assert sorted(w["text"] for w in made["waiting"]) == ["assert a != 256"]
    assert made["waiting"][0] == {"commit": huge, "pr": "3", "path": "src/calc.py", "text": "assert a != 256",
                                  "status": "not checked: over the limit of 256 jobs"}


def test_what_the_last_list_holds_is_checked_again_alone_at_the_head(repo, tmp_path, capsys, monkeypatch):
    first = commit(repo, "base", guards(0, "    return a\n"))
    listed = commit(repo, "listed last night", guards(1))
    new = commit(repo, "new", guards(2))
    found = [artifact(first, "2030-01-01T00:00:00Z"), artifact(listed, "2030-01-02T00:00:00Z", number=42),
             artifact(new, "2030-01-03T00:00:00Z", branch="other"), artifact(new, "2030-01-04T00:00:00Z", fork=True),
             artifact(new, "2030-01-05T00:00:00Z", expired=True)]
    carried = [entry(10, "SURVIVED src/calc.py:2 `assert a != 10`: no related test fails without it"), entry(11)]
    fake_gh(tmp_path, monkeypatch, json.dumps({"artifacts": found}), carried)

    made = plan(repo, capsys)

    log = (tmp_path / "gh.log").read_text()
    assert "repos/owner/name/actions/artifacts?name=guard-mutation-list&" in log
    assert "repos/owner/name/actions/artifacts/42/zip" in log
    assert made["base"] == listed
    # first what never had a result, then the new commits, then the survivors
    assert [(j["commit"], j["text"]) for j in made["jobs"]] == [
        (new, "assert a != 11"), (new, ""), (new, "assert a != 10")]
    assert made["matrix"][0] == {"id": 0, "commit": new, "base": new, "pr": "7", "part": 1, "of": 1,
                                 "path": "src/calc.py", "text": "assert a != 11",
                                 "tests_of": "a" * 40, "seconds": 9000, "minutes": 170}
    assert made["jobs"][0]["entry"] == carried[1] and made["jobs"][0]["guards"] == asserts(11)


def test_the_first_run_takes_the_last_day_of_main(repo, tmp_path, capsys, monkeypatch):
    old = commit(repo, "old", guards(0, "    return a\n"), date=LONG_AGO)
    today = commit(repo, "today", guards(1))
    fake_gh(tmp_path, monkeypatch, '{"artifacts": []}')

    made = plan(repo, capsys)

    assert made["base"] == old and [j["commit"] for j in made["jobs"]] == [today]


def test_a_run_from_a_chosen_commit_carries_nothing_over(repo, tmp_path, capsys, monkeypatch):
    base = commit(repo, "base", guards(0, "    return a\n"))
    commit(repo, "new", guards(1))
    fake_gh(tmp_path, monkeypatch, "not asked")

    made = plan(repo, capsys, "--base", base)

    assert len(made["jobs"]) == 1 and not (tmp_path / "gh.log").exists()


def test_a_first_run_on_a_history_younger_than_a_day_asks_for_a_base(repo, tmp_path, capsys, monkeypatch):
    commit(repo, "today", guards(1))
    fake_gh(tmp_path, monkeypatch, '{"artifacts": []}')

    assert guard_nightly.main(["plan", "--repo", str(repo), "--out", str(tmp_path / "p")]) == 2
    assert "give --base" in capsys.readouterr().err


@pytest.mark.parametrize(("artifacts", "state"), [
    ("exit", None), ("not json", None), ("one", None), ("one", {"not": "a list"}), ("one", [{"path": "src/calc.py"}]),
], ids=["gh fails", "gh says something else", "the list holds no state", "the state is no list", "an entry is not whole"])
def test_a_last_list_that_cannot_be_read_stops_the_plan(repo, tmp_path, capsys, monkeypatch, artifacts, state):
    sha = commit(repo, "old", guards(0, "    return a\n"), date=LONG_AGO)
    commit(repo, "today", guards(1))
    answer = json.dumps({"artifacts": [artifact(sha, "2030-01-01T00:00:00Z")]}) if artifacts == "one" else artifacts
    fake_gh(tmp_path, monkeypatch, answer, state)
    if artifacts == "exit":
        (tmp_path / "bin" / "gh").write_text("#!/bin/sh\nexit 1\n")

    # going on without it would drop what the list carried, or skip commits for good
    assert guard_nightly.main(["plan", "--repo", str(repo), "--out", str(tmp_path / "p")]) == 2
    assert "matrix=" not in capsys.readouterr().out and not (tmp_path / "p").exists()


@pytest.mark.parametrize("base", ["no-such-ref", "--all"])
def test_a_base_that_is_no_commit_stops_the_plan(repo, tmp_path, base):
    commit(repo, "base", guards(1))

    assert guard_nightly.main(["plan", "--repo", str(repo), "--out", str(tmp_path / "p"), f"--base={base}"]) == 2


def job(number: int, *held: int, sha: str = "a" * 40, pr: str = "7", was: dict | None = None) -> dict:
    made = {"id": number, "commit": sha, "pr": pr, "part": 1, "of": 1, "guards": asserts(*held)}
    return {**made, "entry": was} if was else made


def the_list(tmp_path, jobs: list, reports: dict[int, str], waiting: list | None = None) -> tuple[int, list, list[str]]:
    """(exit code, the state the next night reads, the lines a person reads)."""
    for number, text in reports.items():
        folder = tmp_path / "reports" / f"guard-mutation-part-{number}"
        folder.mkdir(parents=True)
        (folder / "guard.txt").write_text(text, encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps({"jobs": jobs, "waiting": waiting or []}), encoding="utf-8")
    code = guard_nightly.main(["list", "--plan", str(tmp_path / "plan.json"), "--reports", str(tmp_path / "reports"),
                               "--out", str(tmp_path / "out")])
    state = json.loads((tmp_path / "out" / "state.json").read_text(encoding="utf-8"))
    text = (tmp_path / "out" / "list.md").read_text(encoding="utf-8")
    return code, state, [line for line in text.splitlines() if line.startswith("- ")]


def said(word: str, number: int, why: str = "") -> str:
    return f"guard-mutation: {word} src/calc.py:{number + 2} `assert a != {number}`" + (f": {why}" if why else "") + "\n"


PASS = "guard-mutation: PASS 1 caught\n"


def test_the_list_is_empty_when_every_guard_was_caught_exempt_or_is_gone(tmp_path):
    report = said("caught", 0) + said("exempt", 1, "reason") + "guard-mutation: gone src/calc.py `assert a != 2`\n" + PASS

    code, state, lines = the_list(tmp_path, [job(0, 0, 1, 2)], {0: report})

    assert (code, state) == (0, [])
    assert lines == ["- aaaaaaaaa (#7): src/calc.py `assert a != 2`"]  # named: a moved guard leaves this way too
    assert "gone" in (tmp_path / "out" / "list.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("word", ["caught", "exempt", "gone"])
def test_a_good_line_of_a_report_without_an_end_clears_nothing(tmp_path, word):
    # two guards of one file with the same statement: the job died after the first
    line = said(word, 0) if word != "gone" else "guard-mutation: gone src/calc.py `assert a != 0`\n"

    code, state, lines = the_list(tmp_path, [job(0, 0, 0)], {0: line})

    assert code == 1 and [(e["text"], e["status"].startswith("not checked: the job gave no result")) for e in state] == [
        ("assert a != 0", True)]
    assert len(lines) == 1  # nothing is named as dropped either


@pytest.mark.parametrize("report", [None, "guard-mutation: caught src/calc.py:2 `assert a`\n",
                                    "guard-mutation: caught src/calc.py:2 `assert a`\nguard-mutation: FAIL 1 caught\n"],
                         ids=["no report", "cut off after a guard of the file", "a result that is no pass"])
def test_a_file_that_could_not_be_searched_stays_when_its_job_gives_no_result(tmp_path, report):
    unsearched = {"id": 0, "commit": "a" * 40, "pr": "7", "part": 1, "of": 1, "guards": [["src/calc.py", ""]]}

    code, state, _ = the_list(tmp_path, [unsearched], {} if report is None else {0: report})

    assert code == 1 and [(e["path"], e["text"]) for e in state] == [("src/calc.py", "")]


def test_a_survivor_and_an_unchecked_guard_are_kept_with_their_commit(tmp_path):
    report = (said("caught", 0) + said("SURVIVED", 1, "no related test fails without it") + "settled: x\n"
              + said("not checked (time cap)", 2) + "guard-mutation: FAIL 1 caught\n")

    code, state, lines = the_list(tmp_path, [job(0, 0, 1, 2)], {0: report})

    survived = "SURVIVED src/calc.py:3 `assert a != 1`: no related test fails without it"
    assert code == 1
    assert state == [entry(1, survived), entry(2, "not checked (time cap) src/calc.py:4 `assert a != 2`")]
    assert lines == [f"- aaaaaaaaa (#7): {survived}",
                     "- aaaaaaaaa (#7): not checked (time cap) src/calc.py:4 `assert a != 2`"]


@pytest.mark.parametrize(("report", "why"), [
    (None, ""),
    ("", ""),
    ("guard-mutation: gh pr view failed; no exemptions can be read\n",
     " (gh pr view failed; no exemptions can be read)"),
    (said("caught", 1), " (caught src/calc.py:3 `assert a != 1`)"),
    (PASS, ""),
], ids=["no report", "an empty one", "the tool stopped", "cut off", "a pass that does not name it"])
def test_a_guard_whose_job_gave_no_result_is_kept(tmp_path, report, why):
    code, state, lines = the_list(tmp_path, [job(0, 0, pr="")], {} if report is None else {0: report})

    status = f"not checked: the job gave no result{why}"
    assert code == 1 and state == [entry(0, status, pr="")]
    assert lines == [f"- aaaaaaaaa: src/calc.py `assert a != 0`: {status}"]


def test_a_carried_guard_leaves_the_list_only_with_a_good_result(tmp_path):
    survived = "SURVIVED src/calc.py:2 `assert a != 0`: no related test fails without it"
    jobs = [job(0, 0, was=entry(0, survived)), job(1, 1, was=entry(1)), job(2, 2, was=entry(2)),
            job(3, 3, was=entry(3, survived.replace("!= 0", "!= 3")))]

    code, state, _ = the_list(tmp_path, jobs, {1: said("caught", 1) + PASS, 2: said("SURVIVED", 2) + "x\n"})

    # a survivor whose job gave nothing is still a survivor
    assert code == 1 and state == [
        entry(0, survived), entry(2, "SURVIVED src/calc.py:4 `assert a != 2`"),
        entry(3, survived.replace("!= 0", "!= 3"))]


def test_a_guard_left_open_by_one_job_stays_though_another_caught_its_twin(tmp_path):
    jobs = [job(0, 0, sha="a" * 40), job(1, 0, sha="b" * 40)]

    _, state, _ = the_list(tmp_path, jobs, {0: said("SURVIVED", 0) + PASS, 1: said("caught", 0) + PASS})

    assert [(e["commit"], e["status"]) for e in state] == [("a" * 40, "SURVIVED src/calc.py:2 `assert a != 0`")]


def test_a_guard_still_on_the_list_is_not_also_named_as_gone(tmp_path):
    jobs = [job(0, 0, sha="a" * 40), job(1, 0, sha="b" * 40)]
    gone = "guard-mutation: gone src/calc.py `assert a != 0`\n" + PASS

    _, state, lines = the_list(tmp_path, jobs, {0: gone, 1: said("SURVIVED", 0) + PASS})

    assert [e["commit"] for e in state] == ["b" * 40]
    assert lines == ["- bbbbbbbbb (#7): SURVIVED src/calc.py:2 `assert a != 0`"]


def test_a_file_that_could_not_be_searched_stays_until_a_job_passes_it(tmp_path):
    unsearched = {"id": 0, "commit": "a" * 40, "pr": "7", "part": 1, "of": 1, "guards": [["src/calc.py", ""]]}
    report = "guard-mutation: cannot mutate src/calc.py: does not parse\nguard-mutation: INCOMPLETE 0 caught\n"

    (tmp_path / "one").mkdir()
    _, state, _ = the_list(tmp_path / "one", [unsearched], {0: report})

    assert state == [{"commit": "a" * 40, "pr": "7", "path": "src/calc.py", "text": "",
                      "status": "cannot mutate src/calc.py: does not parse"}]
    (tmp_path / "two").mkdir()
    assert the_list(tmp_path / "two", [{**unsearched, "entry": state[0]}], {0: said("caught", 0) + PASS})[1] == []


def test_what_waits_for_a_job_is_kept(tmp_path):
    code, state, lines = the_list(tmp_path, [], {}, waiting=[entry(5, "not checked: over the limit of 256 jobs")])

    assert code == 1 and state == [entry(5, "not checked: over the limit of 256 jobs")] and len(lines) == 1


def test_a_plan_that_cannot_be_read_makes_no_list(tmp_path):
    (tmp_path / "plan.json").write_text("{", encoding="utf-8")

    code = guard_nightly.main(["list", "--plan", str(tmp_path / "plan.json"), "--reports", str(tmp_path),
                               "--out", str(tmp_path / "out")])

    assert code == 2 and not (tmp_path / "out").exists()
