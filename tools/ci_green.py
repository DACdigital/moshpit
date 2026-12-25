"""Did the merge queue already pass this exact commit? Asked once, at the start of a push to main.

Usage (the queue-run job of tests.yml): HEAD_SHA=<sha> REPO=<owner/name> GH_TOKEN=... python3 -m tools.ci_green

Writes `green=true` to $GITHUB_OUTPUT only for a completed, successful merge_group run of tests.yml on this sha. No such
run, or no usable answer, writes `green=false`, and the tests run. It always exits 0: the question never fails a run."""

import json
import os
import subprocess
import sys

from tools.release_tag import REPO_RE, SHA_RE, Runner

WORKFLOW = ".github/workflows/tests.yml"


def green_run(answer: object, head: str) -> int | None:
    """The id of a run in the API's answer that passed `head` in the merge queue, or None."""
    runs = answer.get("workflow_runs") if isinstance(answer, dict) else None
    for run in runs if isinstance(runs, list) else []:
        # the request filters too; each field is checked again, so that a wider answer cannot count
        if (isinstance(run, dict) and run.get("event") == "merge_group" and run.get("status") == "completed"
                and run.get("conclusion") == "success" and run.get("head_sha") == head
                and run.get("path") == WORKFLOW and isinstance(run.get("id"), int)):
            return run["id"]
    return None


def ask(head: str, repo: str, runner: Runner) -> tuple[bool, str]:
    """(green, what to say about it)."""
    if not SHA_RE.fullmatch(head) or not REPO_RE.fullmatch(repo):
        return False, "HEAD_SHA or REPO is not valid"
    url = (f"repos/{repo}/actions/workflows/{WORKFLOW.rsplit('/', 1)[1]}/runs"
           f"?head_sha={head}&event=merge_group&status=success&per_page=100")
    try:
        code, out, err = runner(["gh", "api", url])
        if code != 0:
            return False, f"the question failed: {err.strip()[:200]}"
        run = green_run(json.loads(out), head)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as e:
        return False, f"the question failed: {type(e).__name__}"
    if run is None:
        return False, "no green merge queue run of this commit"
    return True, f"the merge queue passed this commit in run {run}: the tests are not run again"


def _system_runner(argv: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=60)
    return p.returncode, p.stdout, p.stderr


def main(runner: Runner = _system_runner) -> int:
    green, say = ask(os.environ.get("HEAD_SHA", ""), os.environ.get("REPO", ""), runner)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"green={'true' if green else 'false'}\n")
    print(say, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(say + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
