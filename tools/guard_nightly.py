"""The nightly guard check of main: what to check, and the one list that is carried from night to night.

    python3 -m tools.guard_nightly plan --out PLAN.json [--base COMMIT] [--repo .]
    python3 -m tools.guard_nightly list --plan PLAN.json --reports DIR --out DIR

A guard is named by its file and statement. It leaves the list only when a job says `caught`, `exempt` or `gone` for it;
everything else (it survived, a time limit, no report, no job left) stays and is checked again the next night.

plan makes the jobs. New guards: each commit main got after the base (first parents only, so one per merged pull
request), its guards against its first parent, GUARDS_PER_PART to a job. Carried guards: the `state.json` of the last
`guard-mutation-list` artifact of main (gh, GH_REPO), each alone in a job at the head of main, with a longer time limit.
What never had a result goes first, survivors last; past MATRIX_LIMIT jobs they wait. The base is the commit that last
list was made at, and on the first run the last commit older than a day. With --base nothing is carried over. It prints
`base=`, `count=` and `matrix=`, and writes the jobs with their guards to PLAN.json.

list reads the reports of the plan's jobs and writes state.json (for the next night) and list.md (for a person, which
also names the guards dropped as `gone`: a moved file takes its guards out this way). A good line counts only in a
report that ends with a result.
Exit 0: nothing on the list. Exit 1: the list has entries. Exit 2: the tool failed.
"""

import argparse
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from tools import guard_mutation, tmpfolder
from tools.guard_mutation import ToolError, git

GUARDS_PER_PART = 2  # one job's share: few, so that its time limit is normally not reached
MATRIX_LIMIT = 256  # GitHub runs no more jobs from one matrix
NEW_LIMIT = (3000, 70)  # a job's seconds of checking and its minutes in all
RETRY_LIMIT = (9000, 170)  # a guard alone that has no good result yet
ARTIFACT = "guard-mutation-list"
MERGED = re.compile(r"Merge pull request #(\d+) from ")
OPEN = ("SURVIVED ", "NO TEST ", "cannot mutate ", "not checked ")  # the report lines a person has to act on
SURVIVED = ("SURVIVED ", "NO TEST ")  # of those, the ones that are a result: a person's turn
GOOD = ("caught ", "exempt ", "gone ")
ENDS = ("PASS", "FAIL", "INCOMPLETE")
ENTRY = ("commit", "pr", "path", "text", "status")
OWN = "not checked: "  # how the statuses this tool words itself begin
NO_RESULT = OWN + "the job gave no result"


def commit_id(repo: Path, name: str) -> str:
    return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}").decode().strip()


def gh_api(what: str) -> bytes:
    done = subprocess.run(["gh", "api", f"repos/{os.environ.get('GH_REPO', '')}/actions/{what}"], capture_output=True,
                          check=False)
    if done.returncode != 0:
        raise ToolError("gh api failed; what the last run listed is not known")
    return done.stdout


def last_list(repo: Path) -> tuple[str, list[dict]]:
    """(the commit the last list of main was made at, its entries); the last commit older than a day and no entry when
    there is no list yet."""
    try:
        found = json.loads(gh_api(f"artifacts?name={ARTIFACT}&per_page=100"))["artifacts"]
        runs = [(a["created_at"], a["id"], a["expired"], a["workflow_run"]) for a in found]
        # the name alone is not enough: a branch or a fork can upload an artifact with it
        ours = [(made, int(number), run["head_sha"]) for made, number, expired, run in runs if not expired
                and run["head_branch"] == "main" and run["head_repository_id"] == run["repository_id"]]
    except (ValueError, KeyError, TypeError):
        raise ToolError("gh api gave no artifact list") from None
    if not ours:
        before = git(repo, "rev-list", "--first-parent", "-1", "--before=24 hours ago", "HEAD").decode().strip()
        if not before:
            raise ToolError("no commit older than a day; give --base")
        return before, []
    _, number, sha = max(ours)
    try:
        with zipfile.ZipFile(io.BytesIO(gh_api(f"artifacts/{number}/zip"))) as archive:
            entries = json.loads(archive.read("state.json"))
        if not isinstance(entries, list) or not all(isinstance(e[key], str) for e in entries for key in ENTRY):
            raise ValueError
    except (zipfile.BadZipFile, ValueError, KeyError, TypeError):
        raise ToolError("the last list cannot be read; nothing it carries may be dropped") from None
    return sha, entries


def new_jobs(repo: Path, base: str) -> list[dict]:
    """One job per (commit after `base`, part of its guards). The commits are checked out in a scratch worktree."""
    log = git(repo, "log", "--first-parent", "--reverse", "--format=%H%x09%s", f"{base}..HEAD")
    commits = [line.split("\t", 1) for line in log.decode("utf-8", errors="replace").splitlines()]
    found: list[dict] = []
    if not commits:
        return found
    with tmpfolder.folder() as tmp:
        at = tmp / "at"
        git(repo, "worktree", "add", "-q", "--detach", str(at), commits[0][0])
        try:
            for sha, subject in commits:
                git(at, "checkout", "-q", "--detach", sha)
                unsearched: list[list[str]] = []
                guards, _, _ = guard_mutation.collect(
                    at.resolve(), f"{sha}^1", lambda _word, path, *_, **__: unsearched.append([path, ""]))
                of = max(-(-len(guards) // GUARDS_PER_PART), 1 if unsearched else 0)
                merged = MERGED.match(subject)
                for k in range(1, of + 1):
                    # the same guards the tool's own --part k/of takes; the first job also answers for unread files
                    held = [[g.path, g.text] for g in guards[k - 1::of]] + (unsearched if k == 1 else [])
                    found.append({"commit": sha, "base": f"{sha}^1", "pr": merged[1] if merged else "", "part": k,
                                  "of": of, "path": "", "text": "", "tests_of": "", "guards": held, "limit": NEW_LIMIT})
        finally:
            git(repo, "worktree", "remove", "--force", str(at))
    return found


def retry_job(entry: dict, head: str) -> dict:
    """A carried guard, alone, where main is now: a test added since then counts."""
    return {"commit": head, "base": head, "pr": entry["pr"], "part": 1, "of": 1, "path": entry["path"],
            "text": entry["text"], "tests_of": entry["commit"], "guards": [[entry["path"], entry["text"]]],
            "limit": RETRY_LIMIT, "entry": entry}


def make_plan(repo: Path, base: str, carried: list[dict]) -> dict:
    head = commit_id(repo, "HEAD")
    unknown = [retry_job(e, head) for e in carried if not e["status"].startswith(SURVIVED)]
    survivors = [retry_job(e, head) for e in carried if e["status"].startswith(SURVIVED)]
    jobs = unknown + new_jobs(repo, base) + survivors
    waiting = [entry for job in jobs[MATRIX_LIMIT:] for entry in (
        [job["entry"]] if "entry" in job else
        [{"commit": job["commit"], "pr": job["pr"], "path": path, "text": text,
          "status": f"{OWN}over the limit of {MATRIX_LIMIT} jobs"} for path, text in job["guards"]])]
    jobs = jobs[:MATRIX_LIMIT]
    for number, job in enumerate(jobs):
        job["id"] = number
    return {"jobs": jobs, "waiting": waiting}


def matrix(job: dict) -> dict:
    seconds, minutes = job["limit"]
    return {**{key: job[key] for key in ("id", "commit", "base", "pr", "part", "of", "path", "text", "tests_of")},
            "seconds": seconds, "minutes": minutes}


def read_report(reports: Path, job: dict) -> list[str]:
    try:
        text = (reports / f"guard-mutation-part-{job['id']}" / "guard.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    mark = "guard-mutation: "
    return [line.removeprefix(mark) for line in text.splitlines() if line.startswith(mark)]


def still_open(path: str, text: str, lines: list[str]) -> str | None:
    """Why the guard stays on the list after a job that reported `lines`; None when nothing is left to do.

    A good line counts only in a report that ends with a result: the lines name a guard by its statement, so in a job
    that died half-way the line of one guard would also answer for a twin it never reached."""
    if text:
        mine = [ln for ln in lines if f"`{text}`" in ln and (f" {path}:" in ln or f" {path} " in ln)]
    else:  # a file that could not be searched: every guard of it, and the run's own PASS
        mine = [ln for ln in lines if f" {path}:" in ln]
    bad = [ln for ln in mine if ln.startswith(OPEN)]
    if bad:
        return bad[-1]
    ended = bool(lines) and lines[-1].startswith(ENDS)
    if ended and (any(ln.startswith(GOOD) for ln in mine) if text else lines[-1].startswith("PASS")):
        return None
    return NO_RESULT + (f" ({lines[-1]})" if lines and not ended else "")


def make_state(plan: dict, reports: Path) -> tuple[list[dict], list[dict]]:
    """(the entries the next night starts from: every guard of the plan that has no good result, once; the guards that
    leave as `gone`, which nothing checks any more)."""
    found: dict[tuple[str, str], dict] = {}
    gone: dict[tuple[str, str], dict] = {}
    for job in plan["jobs"]:
        lines = read_report(reports, job)
        for path, text in job["guards"]:
            status = still_open(path, text, lines)
            was = job.get("entry")
            origin = was or job
            entry = {"commit": origin["commit"], "pr": origin["pr"], "path": path, "text": text}
            if status is None:
                if f"gone {path}" + (f" `{text}`" if text else "") in lines:
                    gone.setdefault((path, text), entry)
                continue
            # a survivor stays one until a job says something else about it
            if was and status.startswith(NO_RESULT) and was["status"].startswith(SURVIVED):
                status = was["status"]
            found.setdefault((path, text), {**entry, "status": status})
    for entry in plan["waiting"]:
        found.setdefault((entry["path"], entry["text"]), entry)
    return list(found.values()), [entry for key, entry in gone.items() if key not in found]


def as_line(entry: dict) -> str:
    path, text, status = entry["path"], entry["text"], entry.get("status", "")
    guard = path + (f" `{text}`" if text else "")
    # a report line names the guard itself; a status of our own does not, though it may quote another guard's line
    what = f"{guard}: {status}" if status.startswith(OWN) else status or guard
    pr = f" (#{entry['pr']})" if entry["pr"] else ""
    return f"- {entry['commit'][:9]}{pr}: {what}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = ap.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--repo", default=".")
    plan.add_argument("--base", default="")
    plan.add_argument("--out", required=True)
    listing = commands.add_parser("list")
    listing.add_argument("--plan", required=True)
    listing.add_argument("--reports", required=True)
    listing.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        if args.command == "plan":
            repo = Path(args.repo).resolve()
            base, carried = (args.base, []) if args.base else last_list(repo)
            base = commit_id(repo, base)
            made = make_plan(repo, base, carried)
            Path(args.out).write_text(json.dumps(made), encoding="utf-8")
            jobs = [matrix(job) for job in made["jobs"]]
            print(f"base={base}\ncount={len(jobs)}\nmatrix={json.dumps(jobs)}")
            return 0
        try:
            made = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ToolError("the plan cannot be read") from None
        entries, gone = make_state(made, Path(args.reports))
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        body = "\n".join(map(as_line, entries)) or "Nothing to do: every guard is caught by a test or exempt."
        if gone:
            body += ("\n\n## Dropped as gone\n\nThe statement is not in that file any more, so nothing checks it. If it "
                     "only moved to another file, check it there by hand.\n\n" + "\n".join(map(as_line, gone)))
        (out / "list.md").write_text(f"# Guard mutation: {len(entries)} to work off\n\n{body}\n", encoding="utf-8")
        (out / "state.json").write_text(json.dumps(entries, indent=1), encoding="utf-8")
        return 1 if entries else 0
    except ToolError as err:
        print(f"guard-nightly: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
