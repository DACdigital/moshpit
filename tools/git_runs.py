"""The git versions of CI: when git 2.43 runs on main, what a red run reports, and how old the runner's git is.

Jobs of tests.yml call it:
  python3 -m tools.git_runs moved              (HEAD_SHA, REPO, RUN_ID, FORCE, GH_TOKEN)
  python3 -m tools.git_runs report REPORT...   (HEAD_SHA, SINCE, REPO, RUN_URL, GH_TOKEN)
  python3 -m tools.git_runs latest             (GH_TOKEN)

`moved` writes `run` and `since` to $GITHUB_OUTPUT: run=false only when the last git 2.43 run tested this commit, and
since=<the newest commit that passed one>. No usable answer means run=true. `report` keeps one open issue with the
failing tests of the part reports (tests/ci_part.py). `latest` says which git the runner has next to the latest stable
one, with a warning when it is older; it never fails a run.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from tools.release_tag import REPO_RE, SHA_RE, Runner

WORKFLOW = "tests.yml"
EVENTS = ("schedule", "workflow_dispatch")
GATE = "git matrix (2.43)"  # this job runs in such a run only when the parts did, so its result is the run's
TITLE = "git 2.43: the test suite fails on main"
AUTHOR = "github-actions[bot]"
SHOWN = 200  # failing tests named in the issue
ASKED = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def _api(runner: Runner, *args: str) -> object:
    code, out, err = runner(["gh", "api", *args])
    if code != 0:
        raise ValueError(f"gh api failed: {err.strip()[:200]}")
    return json.loads(out)


def history(repo: str, own_run: str, runner: Runner) -> tuple[str, str]:
    """(the commit of the last git 2.43 run, the newest commit that passed one); '' when there is none."""
    runs = []
    for event in EVENTS:
        answer = _api(runner, f"repos/{repo}/actions/workflows/{WORKFLOW}/runs"
                              f"?branch=main&event={event}&status=completed&per_page=100")
        runs += answer["workflow_runs"]
    last = ""
    for run in sorted(runs, key=lambda r: r["id"], reverse=True):
        if str(run["id"]) == own_run or run["conclusion"] == "cancelled":
            continue
        jobs = _api(runner, f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        result = next((j["conclusion"] for j in jobs if j["name"] == GATE), None)
        if result not in ("success", "failure"):
            continue  # main had not moved: nothing was tested
        last = last or run["head_sha"]
        if result == "success":
            return last, run["head_sha"]
    return last, ""


def moved(env: dict[str, str], runner: Runner) -> tuple[bool, str, str]:
    """(run, since, what to say)."""
    head, repo = env.get("HEAD_SHA", ""), env.get("REPO", "")
    try:
        if not SHA_RE.fullmatch(head) or not REPO_RE.fullmatch(repo):
            raise ValueError("HEAD_SHA or REPO is not valid")
        last, green = history(repo, env.get("RUN_ID", ""), runner)
    except ASKED as e:
        return True, "", f"git 2.43 runs: the earlier runs could not be read ({e})"
    since = green if SHA_RE.fullmatch(green) else ""
    if last == head and env.get("FORCE") != "true":
        return False, since, f"git 2.43 does not run: main has not moved since its last run ({head[:12]})"
    return True, since, f"git 2.43 runs on {head[:12]}; last green run: {since[:12] or 'none found'}"


def failed_tests(paths: list[str]) -> list[str]:
    failed: set[str] = set()
    for path in paths:
        try:
            failed.update(str(t) for t in json.loads(Path(path).read_text(encoding="utf-8"))["failed"])
        except ASKED:
            continue
    return sorted(failed)


def issue_body(env: dict[str, str], failed: list[str]) -> str:
    head, since, repo = env["HEAD_SHA"], env.get("SINCE", ""), env["REPO"]
    lines = [f"The whole suite on git 2.43 failed on main at {head}.", "", f"Run: {env['RUN_URL']}", ""]
    if since and since != head:
        lines.append(f"Commits since the last green run: https://github.com/{repo}/compare/{since}...{head}")
    else:
        lines.append("Commit range: unknown, no earlier green run of another commit was found.")
    lines.append("")
    if not failed:
        lines.append("The reports name no failing test: a job failed outside the tests, or a skip is not allowed. "
                     "See the run.")
        return "\n".join(lines)
    # a code block, so that no test id mentions a person or links an issue
    lines += ["Failing tests:", "", "```", *(t.replace("`", "'").replace("\n", " ")[:300] for t in failed[:SHOWN])]
    if len(failed) > SHOWN:
        lines.append(f"and {len(failed) - SHOWN} more")
    return "\n".join([*lines, "```"])


def report(env: dict[str, str], paths: list[str], runner: Runner) -> str:
    """Open the issue, or rewrite the open one. A list that cannot be read raises: no second issue."""
    repo = env["REPO"]
    if not REPO_RE.fullmatch(repo) or not SHA_RE.fullmatch(env["HEAD_SHA"]):
        raise ValueError("HEAD_SHA or REPO is not valid")
    body = issue_body(env, failed_tests(paths))
    issues = _api(runner, f"repos/{repo}/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100")
    for issue in issues:
        if issue["title"] == TITLE and issue["user"]["login"] == AUTHOR and "pull_request" not in issue:
            _api(runner, "--method", "PATCH", f"repos/{repo}/issues/{int(issue['number'])}", "-f", f"body={body}")
            return f"updated issue {int(issue['number'])}"
    made = _api(runner, f"repos/{repo}/issues", "-f", f"title={TITLE}", "-f", f"body={body}")
    return f"opened issue {int(made['number'])}"


def _version(text: str) -> tuple[int, ...] | None:
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(int(n) for n in found.groups()) if found else None


def latest(runner: Runner) -> tuple[str, bool]:
    """(what to say, whether the runner's git is older than the latest stable or that cannot be told)."""
    mine = stable = None
    try:
        code, out, _ = runner(["git", "--version"])
        mine = _version(out) if code == 0 else None
        refs = _api(runner, "repos/git/git/git/matching-refs/tags/v")
        tags = [r["ref"] for r in refs if re.fullmatch(r"refs/tags/v\d+\.\d+\.\d+", r["ref"])]
        stable = max((v for t in tags if (v := _version(t))), default=None)
    except ASKED:
        pass
    have, want = (".".join(map(str, v)) if v else "unknown" for v in (mine, stable))
    say = (f"git matrix (latest): the suite was not run here. It runs once, in the `pytest` check of the merge queue, "
           f"on the runner's git {have}. Latest stable git: {want}.")
    if not mine or not stable:
        return f"{say} The two could not be compared.", True
    if mine < stable:
        return f"{say} The runner's git is older, so git {want} is not tested.", True
    return say, False


def _write(name: str, text: str) -> None:
    if path := os.environ.get(name):
        with open(path, "a", encoding="utf-8") as out:
            out.write(text + "\n")


def _system_runner(argv: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=60)
    return p.returncode, p.stdout, p.stderr


def main(argv: list[str], runner: Runner = _system_runner) -> int:
    env = dict(os.environ)
    if argv == ["moved"]:
        run, since, say = moved(env, runner)
        _write("GITHUB_OUTPUT", f"run={'true' if run else 'false'}\nsince={since}")
    elif argv[:1] == ["report"]:
        say = report(env, argv[1:], runner)
    elif argv == ["latest"]:
        say, warn = latest(runner)
        if warn:
            print(f"::warning title=git version::{say}")
    else:
        print("git_runs: moved, report REPORT... or latest", file=sys.stderr)
        return 2
    print(say, flush=True)
    _write("GITHUB_STEP_SUMMARY", say)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
