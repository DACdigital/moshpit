"""The nightly guard check of main: what to check, and the one list a person works off.

    python3 -m tools.guard_nightly plan [--base COMMIT] [--repo .]
    python3 -m tools.guard_nightly list --reports DIR --out FILE

plan takes each commit main got after the base (first parents only, so one per merged pull request), counts the guards
it added (tools/guard_mutation.py against its first parent) and prints `matrix=`: one job per commit with a guard,
split into parts of GUARDS_PER_PART. `over=` holds the jobs past MATRIX_LIMIT. Without --base the base is the commit of
the last `guard-mutation-list` artifact of main (gh, GH_REPO), and on the first run the last commit older than a day.

list reads the report of every job named in the PLAN and OVER environment variables (the plan's `matrix=` and `over=`)
and writes what survived or was not checked. Exit 0: nothing. Exit 1: the list has entries. Exit 2: the tool failed.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from tools import guard_mutation, tmpfolder
from tools.guard_mutation import ToolError, git

GUARDS_PER_PART = 2  # one job's share: few, so that its time limit is normally not reached
MATRIX_LIMIT = 256  # GitHub runs no more jobs from one matrix
ARTIFACT = "guard-mutation-list"
MERGED = re.compile(r"Merge pull request #(\d+) from ")
OPEN = ("SURVIVED ", "NO TEST ", "cannot mutate ", "not checked ")  # the report lines a person has to act on
ENDS = ("PASS", "FAIL", "INCOMPLETE")


def commit_id(repo: Path, name: str) -> str:
    return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}").decode().strip()


def last_listed(repo: Path) -> str:
    """The commit the last list of main was made at; the last commit older than a day when there is none yet."""
    where = f"repos/{os.environ.get('GH_REPO', '')}/actions/artifacts?name={ARTIFACT}&per_page=100"
    done = subprocess.run(["gh", "api", where], capture_output=True, encoding="utf-8", errors="replace", check=False)
    if done.returncode != 0:
        raise ToolError("gh api failed; which commits were checked is not known")
    try:
        runs = [(a["created_at"], a["workflow_run"]) for a in json.loads(done.stdout)["artifacts"]]
        # the name alone is not enough: a branch or a fork can upload an artifact with it
        ours = [(made, run["head_sha"]) for made, run in runs
                if run["head_branch"] == "main" and run["head_repository_id"] == run["repository_id"]]
    except (ValueError, KeyError, TypeError):
        raise ToolError("gh api gave no artifact list") from None
    if ours:
        return max(ours)[1]
    before = git(repo, "rev-list", "--first-parent", "-1", "--before=24 hours ago", "HEAD").decode().strip()
    if not before:
        raise ToolError("no commit older than a day; give --base")
    return before


def jobs(repo: Path, base: str) -> list[dict[str, object]]:
    """One entry per (commit after `base`, part of its guards). The commits are checked out in a scratch worktree."""
    log = git(repo, "log", "--first-parent", "--reverse", "--format=%H%x09%s", f"{base}..HEAD")
    commits = [line.split("\t", 1) for line in log.decode("utf-8", errors="replace").splitlines()]
    found: list[dict[str, object]] = []
    if not commits:
        return found
    with tmpfolder.folder() as tmp:
        at = tmp / "at"
        git(repo, "worktree", "add", "-q", "--detach", str(at), commits[0][0])
        try:
            for sha, subject in commits:
                git(at, "checkout", "-q", "--detach", sha)
                guards, _, unsearched = guard_mutation.collect(at.resolve(), f"{sha}^1", lambda *_, **__: None)
                count = len(guards) + unsearched
                of = -(-count // GUARDS_PER_PART)
                merged = MERGED.match(subject)
                found += [{"commit": sha, "pr": merged[1] if merged else "", "part": k, "of": of}
                          for k in range(1, of + 1)]
        finally:
            git(repo, "worktree", "remove", "--force", str(at))
    return found


def open_items(job: dict, reports: Path) -> list[str]:
    """What of one job's report a person has to look at; a job without a result is one such thing."""
    unfinished = f"not checked, part {job['part']} of {job['of']}: "
    report = reports / f"guard-mutation-part-{job['commit']}-{job['part']}" / "guard.txt"
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [unfinished + "no report"]
    mark = "guard-mutation: "
    lines = [line.removeprefix(mark) for line in text.splitlines() if line.startswith(mark)]
    items = [line for line in lines if line.startswith(OPEN)]
    if not any(line.startswith(ENDS) for line in lines):
        last = f" ({lines[-1]})" if lines else ""
        items.append(f"{unfinished}the report ends without a result{last}")
    return items


def make_list(planned: list[dict], over: list[dict], reports: Path) -> list[str]:
    def entry(job: dict, item: str) -> str:
        pr = f" (#{job['pr']})" if job["pr"] else ""
        return f"- {job['commit'][:9]}{pr}: {item}"

    found = [entry(job, item) for job in planned for item in open_items(job, reports)]
    return found + [entry(job, f"not checked, part {job['part']} of {job['of']}: over the limit of {MATRIX_LIMIT} jobs")
                    for job in over]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = ap.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--repo", default=".")
    plan.add_argument("--base", default="")
    listing = commands.add_parser("list")
    listing.add_argument("--reports", required=True)
    listing.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        if args.command == "plan":
            repo = Path(args.repo).resolve()
            base = commit_id(repo, args.base or last_listed(repo))
            found = jobs(repo, base)
            run, over = found[:MATRIX_LIMIT], found[MATRIX_LIMIT:]
            print(f"base={base}\ncount={len(run)}\nmatrix={json.dumps(run)}\nover={json.dumps(over)}")
            return 0
        items = make_list(json.loads(os.environ["PLAN"]), json.loads(os.environ["OVER"]), Path(args.reports))
        body = "\n".join(items) if items else "Nothing to do: every guard is caught by a test or exempt."
        Path(args.out).write_text(f"# Guard mutation: {len(items)} to work off\n\n{body}\n", encoding="utf-8")
        return 1 if items else 0
    except ToolError as err:
        print(f"guard-nightly: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
