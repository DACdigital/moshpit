"""Can the token on this computer do what the merge step assumes? An operator runs this by hand, once, against an empty
scratch repository they name; nothing in the service calls it, and no test here reaches the network.

Usage: python3 -m tools.scratch_live_check <clone-dir>

<clone-dir> is a local clone with no commit of its own whose origin is that empty scratch repository: a folder that
already holds commits is refused, because `checkout -B main` would move them onto main and push them there. The script
pushes a probe commit to main and a probe branch, opens a draft pull request, marks it ready with `gh pr ready` (the
REST update has no draft field), reads the checks and statuses of its head commit, merges it and reads main back.
Each of the six points prints one fixed line.

The token is never read, never passed and never printed: gh's own auth does every call, and the lines carry only fixed
words, counts and shas. Exit 0 when every point passes, 1 when a point fails (reported, no traceback), 2 when the
folder is refused, a write did not land or a call did not finish.
"""

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from tools.release_tag import SHA_RE, Runner

PROBE_FILE = "LIVE-CHECK.md"
PROBE_BRANCH = "live-check-probe"
WORKFLOW_FILE = ".github/workflows/live-check.yml"
# Only the ready event: the checks then prove that leaving draft starts them, and a draft that never leaves is caught
# by the merge point, which GitHub refuses for a draft.
WORKFLOW = """name: live check
on:
  pull_request:
    types: [ready_for_review]
jobs:
  echo:
    runs-on: ubuntu-latest
    steps:
      - run: echo "live check"
"""
ATTEMPTS = 12  # how often the head commit is read while the checks start
STEP_SECONDS = 5  # between two reads: at most ATTEMPTS * STEP_SECONDS, and Actions is usually faster
READS = {"check_runs": "check-runs", "check_suites": "check-suites", "statuses": "status"}
STATES = {"ahead", "behind", "diverged", "identical"}
# The whole url form, matched from its beginning: scp-like "<user>@github.com:<owner>/<repo>", or a scheme, an
# optional user and the host github.com. A host of another kind whose path carries github.com is not one, and neither
# is "mygithub.com" or "evilgithub.com".
ORIGIN_RE = re.compile(
    r"(?:^[^/@:\s]+@github\.com:|^(?:https?|ssh)://(?:[^/@:\s]+@)?github\.com/)"
    r"(\w[\w.-]*)/([\w.-]+?)(?:\.git)?/?$"
)
IDENTITY = ["-c", "user.name=moshpit live check", "-c", "user.email=live-check@example.invalid"]


class Refused(Exception):
    """The folder is not the empty scratch clone this script needs, or a write did not land."""


def system_runner(argv: list[str]) -> tuple[int, str, str]:
    done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=120)
    return done.returncode, done.stdout, done.stderr


def git(directory: Path, runner: Runner, *args: str) -> tuple[int, str, str]:
    return runner(["git", "-C", str(directory), *args])


def gh(runner: Runner, url: str, *args: str) -> tuple[int, str, str]:
    return runner(["gh", "api", url, *args])


def gh_cli(runner: Runner, *args: str) -> tuple[int, str, str]:
    """A gh subcommand that is not an API call. Leaving draft has one: the REST update of a pull request carries no
    draft field and ignores it, so this uses `gh pr ready`, the command the service's own forge client uses."""
    return runner(["gh", *args])


def scratch_clone(directory: Path, runner: Runner) -> str:
    """The owner/repo of origin; Refused when the folder is not a clean clone with no commit at all of an empty GitHub
    repository: commits the folder already holds would be moved onto main by `checkout -B main` and pushed there."""
    if git(directory, runner, "rev-parse", "--git-dir")[0] != 0:
        raise Refused("that folder is not a git clone")
    code, out, _ = git(directory, runner, "status", "--porcelain")
    if code != 0:
        raise Refused("the worktree could not be read")
    if out.strip():
        raise Refused("the clone has uncommitted changes; commit or stash them first")
    code, count, _ = git(directory, runner, "rev-list", "--all", "--count")
    if code != 0:
        raise Refused("the commits of the clone could not be counted")
    if count.strip() not in ("", "0"):
        raise Refused("the clone already has commits; this script needs a clone with no commit at all")
    code, url, _ = git(directory, runner, "remote", "get-url", "origin")
    if code != 0:
        raise Refused("the clone has no remote named origin")
    code, refs, _ = git(directory, runner, "ls-remote", "origin")
    if code != 0:
        raise Refused("origin could not be read")
    if refs.strip():
        raise Refused("origin is not empty: this script needs a repository with no refs at all")
    found = ORIGIN_RE.search(url.strip())
    if not found:
        raise Refused("origin is not a github.com repository")
    return f"{found[1]}/{found[2]}"


def write_probe(directory: Path, text: str) -> None:
    try:
        (directory / PROBE_FILE).write_text(text, encoding="utf-8")
        (directory / WORKFLOW_FILE).parent.mkdir(parents=True, exist_ok=True)
        (directory / WORKFLOW_FILE).write_text(WORKFLOW, encoding="utf-8")
    except OSError:
        raise Refused("the probe files could not be written") from None


def _land(directory: Path, runner: Runner, steps: tuple[tuple[str, ...], ...], what: str) -> None:
    for args in steps:
        if git(directory, runner, *args)[0] != 0:
            raise Refused(f"{what} did not land")


def push_main(directory: Path, runner: Runner) -> str:
    """The contents write: a probe commit with a trivial workflow on main, pushed to the empty repository."""
    write_probe(directory, "# live check\n\nprobe commit on main\n")
    _land(directory, runner,
          (("checkout", "-B", "main"), ("add", PROBE_FILE, WORKFLOW_FILE),
           (*IDENTITY, "commit", "-qm", "live check: probe commit on main"),
           ("push", "-q", "origin", "HEAD:refs/heads/main")),
          "the contents write")
    code, out, _ = git(directory, runner, "rev-parse", "HEAD")
    head = out.strip()
    if code != 0 or not SHA_RE.fullmatch(head):
        raise Refused("the head commit could not be read")
    return head


def push_probe_branch(directory: Path, runner: Runner) -> None:
    """One more commit on a probe branch, so the pull request has something to merge."""
    write_probe(directory, "# live check\n\nprobe commit on the branch\n")
    _land(directory, runner,
          (("checkout", "-b", PROBE_BRANCH), ("add", PROBE_FILE, WORKFLOW_FILE),
           (*IDENTITY, "commit", "-qm", "live check: probe commit on the branch"),
           ("push", "-q", "origin", PROBE_BRANCH)),
          "the probe branch")


def open_draft(runner: Runner, repo: str) -> tuple[int, str]:
    """A draft pull request from the probe branch into main: its number and the sha of its head commit."""
    code, out, _ = gh(runner, f"repos/{repo}/pulls", "-f", "title=live check", "-f", f"head={PROBE_BRANCH}",
                      "-f", "base=main", "-f", "draft=true")
    if code != 0:
        raise Refused("the draft pull request was not opened")
    try:
        answer = json.loads(out)
        number, head = int(answer["number"]), str(answer["head"]["sha"])
    except (KeyError, TypeError, ValueError):
        raise Refused("the answer about the pull request had no number") from None
    if not SHA_RE.fullmatch(head):
        raise Refused("the answer about the pull request had no head commit")
    return number, head


def read_checks(runner: Runner, repo: str, sha: str) -> tuple[dict[str, int | None], dict[str, str]]:
    """What the head commit shows now. counts[name] is how many items that endpoint holds, or None when it could not
    be read; answers[name] says how the call went: readable, unreadable, refused <code> or failed."""
    counts: dict[str, int | None] = {}
    answers: dict[str, str] = {}
    for name, tail in READS.items():
        code, out, err = gh(runner, f"repos/{repo}/commits/{sha}/{tail}")
        if code != 0:
            found = re.search(r"HTTP (\d{3})", err)
            counts[name], answers[name] = None, (f"refused {found[1]}" if found else "failed")
            continue
        try:
            answer = json.loads(out)
            counts[name] = len(answer["statuses"]) if name == "statuses" else int(answer["total_count"])
            answers[name] = "readable"
        except (KeyError, TypeError, ValueError):
            counts[name], answers[name] = None, "unreadable"
    return counts, answers


def wait_a_step() -> None:
    time.sleep(STEP_SECONDS)  # noqa: TID251  the live run waits between two reads; a test counts reads instead


def wait_for_checks(runner: Runner, repo: str, sha: str, nap: Callable[[], None]) -> tuple[dict, dict]:
    """Read the head commit until something shows, ATTEMPTS times at most: counted work, not a wall clock."""
    counts, answers = read_checks(runner, repo, sha)
    for _ in range(ATTEMPTS - 1):
        if any(counts.values()):
            break
        nap()
        counts, answers = read_checks(runner, repo, sha)
    return counts, answers


def merge_pull_request(runner: Runner, repo: str, number: int, sha: str) -> tuple[bool, str]:
    """The merge call as a merge commit on that exact head, then main read back: (passed, what to say)."""
    code, _, _ = gh(runner, f"repos/{repo}/pulls/{number}/merge", "-X", "PUT", "-f", f"sha={sha}",
                    "-f", "merge_method=merge")
    if code != 0:
        return False, "the merge call was refused"
    code, out, _ = gh(runner, f"repos/{repo}/compare/{sha}...main", "--jq", ".status")
    status = out.strip()
    if code != 0 or status not in STATES:
        return False, "main could not be read back"
    if status != "ahead":
        return False, f"main does not hold that commit, it is '{status}' of it"
    return True, ""


def run(directory: Path, runner: Runner, log: Callable[[str], None],
        nap: Callable[[], None] | None = None) -> int:
    """One fixed line per point, in the order the plan lists them. A failed point is reported and the run goes on."""
    folder = Path(directory)
    failed = 0
    try:
        repo = scratch_clone(folder, runner)
        log(f"1 contents write: pass (main is at {push_main(folder, runner)[:12]})")
        push_probe_branch(folder, runner)
        number, head = open_draft(runner, repo)
        log(f"2 pull requests write: pass (draft {number} from {PROBE_BRANCH})")
        ready = gh_cli(runner, "pr", "ready", str(number), "-R", repo)[0] == 0
        counts, answers = wait_for_checks(runner, repo, head, nap or wait_a_step)
        shown = sum(count for count in counts.values() if count)
        if not ready:
            log("3 leaving draft starts checks: fail (the pull request could not be marked ready)")
            failed += 1
        elif shown:
            log(f"3 leaving draft starts checks: pass ({shown} shown on the head commit)")
        else:
            log(f"3 leaving draft starts checks: fail (nothing appeared in {ATTEMPTS} reads)")
            failed += 1
        held = [f"{name} {counts[name]}" for name in counts if counts[name] is not None]
        if held:
            log(f"4 read checks and statuses: pass ({', '.join(held)})")
        else:
            log("4 read checks and statuses: fail (no endpoint could be read)")
            failed += 1
        answer = answers.get("check_runs", "failed")
        if answer == "readable":
            log("5 fine-grained check runs: pass (readable)")
        elif answer == "refused 403":  # the token has no permission for that read: an answer, not a fault
            log("5 fine-grained check runs: pass (not readable, refused 403)")
        else:
            log(f"5 fine-grained check runs: fail ({answer})")
            failed += 1
        passed, said = merge_pull_request(runner, repo, number, head)
        if passed:
            log("6 merge: pass (main holds the merge commit)")
        else:
            log(f"6 merge: fail ({said})")
            failed += 1
    except Refused as refused:
        log(f"refused: {refused}")
        return 2
    except subprocess.TimeoutExpired:  # a child over its timeout: one fixed line, never its text or its argv
        log("stopped: a git or gh call did not finish; the points after it were not checked")
        return 2
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python3 -m tools.scratch_live_check <clone-dir>", flush=True)
        return 2
    return run(Path(args[0]), system_runner, lambda message: print(message, flush=True))


if __name__ == "__main__":
    sys.exit(main())
