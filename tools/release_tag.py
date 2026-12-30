"""Tag the head commit of main after a green run of the tests workflow: a feat merge raises the minor number.

Usage (the release-tag job of tests.yml, which runs on a push to main after every test job): HEAD_SHA=<sha> REPO=<owner/name> GH_TOKEN=... python3 tools/release_tag.py

The latest tag is the highest vX.Y.Z in semver order; other tags are ignored. No tag yet: v0.1.0. A merge whose pull
request title starts "feat:" raises the minor number (v0.1.340 -> v0.2.0); every other merge, and every merge whose
title has no type, raises the last number. The major number is set only by hand: the next automatic tag continues from
the highest one. Nothing is pushed to a branch.

The titles come from all merge commits since the latest tag, so a skipped tag run or a stack loses no feat. Only a
merge whose subject starts "Merge pull request #" has a title of its own: a "Merge remote-tracking branch" commit is
skipped.

Not every merge gets a tag. GitHub keeps one waiting run per concurrency group, so when three merges land close
together the middle one is dropped while the first runs, and its commit stays untagged. The version numbers have no
gaps: the next tag is always the highest tag plus one feat step or one patch step.

The rules are pure functions (parse_tag, latest_tag, title_type, next_tag, skip_reason, plan). run() is the thin
caller: every git and gh command goes through one runner function, so tests give it a fake."""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# the title types a merge can carry; "feat" is the only one that raises the minor number
TYPE_RE = re.compile(r"^(feat|fix|chore|docs|test|refactor|perf|ci):")

# main as the job fetched it (the checkout is the pushed commit itself, so HEAD would prove nothing)
MAIN_REF = "origin/main"

Runner = Callable[[list[str]], tuple[int, str, str]]  # argv -> (exit code, stdout, stderr)


@dataclass(frozen=True)
class Plan:
    tag: str | None  # the tag to create, or None to do nothing
    reason: str = ""  # why nothing is done


def parse_tag(name: str) -> tuple[int, int, int] | None:
    m = TAG_RE.fullmatch(name)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def latest_tag(names) -> str | None:
    versions = [(v, n) for n in names if (v := parse_tag(n))]
    return max(versions)[1] if versions else None


def title_type(title: str) -> str | None:
    """The type of a pull request title, or None when it has none. The type is the anchored first token before the
    colon: the word "feat" inside a sentence is not one, a capital is not the type, and only the bare form counts:
    "feat(ui):" and "feat!:" have no type and raise the last number."""
    m = TYPE_RE.match(title)
    return m.group(1) if m else None


def merge_titles(runner: Runner, since: str, head: str) -> list[str]:
    """Pull request titles of all merge commits in since..head. Records are NUL-separated, so no record is cut by a
    newline inside a message; git writes a newline after every NUL, so each record is stripped before its lines are
    read. Only a record whose subject starts "Merge pull request #" has a title of its own: a "Merge remote-tracking
    branch" commit carries no pull request title and is skipped."""
    code, out, _ = runner(["git", "log", "--merges", f"{since}..{head}", "--format=%B%x00"])
    if code != 0:
        raise RuntimeError("could not read the merge titles")
    titles = []
    for record in out.split("\0"):
        lines = record.strip().splitlines()
        if not lines or not lines[0].startswith("Merge pull request #"):
            continue
        title = next((ln.strip() for ln in lines[1:] if ln.strip()), "")
        if title:
            titles.append(title)
    return titles


def next_tag(latest: str | None, has_feat: bool = False) -> str:
    v = parse_tag(latest) if latest else None
    if v is None:
        return "v0.1.0"
    if has_feat:
        return f"v{v[0]}.{v[1] + 1}.0"
    return f"v{v[0]}.{v[1]}.{v[2] + 1}"


def skip_reason(tags: dict[str, str], head: str, is_ancestor: Callable[[str, str], bool],
                on_main: bool) -> str | None:
    """Why this commit gets no tag, or None when it gets one. These checks need no titles: the caller reads them
    first, so a failing git log can never turn a skip into a failure."""
    if not on_main:
        return "the commit is not on main"
    versions = {n: c for n, c in tags.items() if parse_tag(n)}
    for n, c in versions.items():
        if c == head:
            return f"the commit already has the tag {n}"
    latest = latest_tag(versions)
    if latest is not None and not is_ancestor(versions[latest], head):
        return f"the commit does not descend from {latest}: a newer run already tagged"
    return None


def plan(tags: dict[str, str], head: str, is_ancestor: Callable[[str, str], bool], on_main: bool,
         titles: Sequence[str] = ()) -> Plan:
    """tags: name -> commit. is_ancestor(a, b): a is b or a is reachable from b. titles: the pull request titles of
    all merge commits since the latest tag; one of them a "feat" raises the minor number."""
    reason = skip_reason(tags, head, is_ancestor, on_main)
    if reason is not None:
        return Plan(None, reason)
    versions = {n: c for n, c in tags.items() if parse_tag(n)}
    has_feat = any(title_type(t) == "feat" for t in titles)
    return Plan(next_tag(latest_tag(versions), has_feat))


def list_tags(repo: str, runner: Runner) -> dict[str, str]:
    """Tag name -> commit, from the API (a retry needs the tags other runs made a moment ago)."""
    code, out, _ = runner(["gh", "api", "--paginate", f"repos/{repo}/git/matching-refs/tags/v",
                             "--jq", r'.[] | [.ref, .object.type, .object.sha] | @tsv'])
    if code != 0:
        raise RuntimeError("could not list the tags")
    tags = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].startswith("refs/tags/"):
            continue
        ref, kind, sha = parts
        if kind == "tag":  # an annotated tag points at a tag object: follow it to the commit
            code, out2, _ = runner(["gh", "api", f"repos/{repo}/git/tags/{sha}", "--jq", ".object.sha"])
            if code != 0:
                raise RuntimeError("could not read an annotated tag")
            sha = out2.strip()
        tags[ref.removeprefix("refs/tags/")] = sha
    return tags


def _is_ancestor(runner: Runner) -> Callable[[str, str], bool]:
    def check(a: str, b: str) -> bool:
        code, _, _ = runner(["git", "merge-base", "--is-ancestor", a, b])
        if code not in (0, 1):
            raise RuntimeError("git could not compare two commits")
        return code == 0

    return check


def run(head: str, repo: str, runner: Runner, log: Callable[[str], None]) -> int:
    """0: tagged or skipped (the reason is logged). 1: failed."""
    if not SHA_RE.fullmatch(head) or not REPO_RE.fullmatch(repo):
        log("release-tag failed: HEAD_SHA or REPO is not valid")
        return 1
    try:
        for attempt in (1, 2):
            tags = list_tags(repo, runner)
            check = _is_ancestor(runner)
            versions = {n: c for n, c in tags.items() if parse_tag(n)}
            latest = latest_tag(versions)
            on_main = check(head, MAIN_REF)
            reason = skip_reason(tags, head, check, on_main)
            if reason is not None:
                log(f"release-tag skipped: {reason}")
                return 0
            # the titles are read only after the skip checks: a git log error must not fail a run that would skip
            titles = merge_titles(runner, versions[latest], head) if latest else []
            p = plan(tags, head, check, on_main=on_main, titles=titles)
            code, _, err = runner(["gh", "api", f"repos/{repo}/git/refs", "-f", f"ref=refs/tags/{p.tag}",
                                   "-f", f"sha={head}"])
            if code == 0:
                log(f"release-tag created {p.tag}")
                return 0
            if "422" not in err and "already exists" not in err:
                log(f"release-tag failed: the tag {p.tag} was not created")
                return 1
            log(f"release-tag: {p.tag} exists already" + (", trying again" if attempt == 1 else ""))
        log("release-tag failed: the tag still exists after a second try")
    except RuntimeError as e:
        log(f"release-tag failed: {e}")
    return 1


def _system_runner(argv: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=120)
    return p.returncode, p.stdout, p.stderr


def main() -> int:
    return run(os.environ.get("HEAD_SHA", ""), os.environ.get("REPO", ""), _system_runner,
               lambda m: print(m, flush=True))


if __name__ == "__main__":
    sys.exit(main())
