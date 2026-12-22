"""Tag the head commit of main with the next patch version after a green run of the tests workflow.

Usage (the release-tag job of tests.yml, which runs on a push to main after every test job): HEAD_SHA=<sha> REPO=<owner/name> GH_TOKEN=... python3 tools/release_tag.py

The latest tag is the highest vX.Y.Z in semver order; other tags are ignored. No tag yet: v0.1.0. A minor or major bump
is a tag a human pushes by hand: the next automatic tag continues from the highest one. Nothing is pushed to a branch.

Not every merge gets a tag. GitHub keeps one waiting run per concurrency group, so when three merges land close
together the middle one is dropped while the first runs, and its commit stays untagged. The version numbers have no
gaps: the next tag is always the highest plus one.

The rules are pure functions (parse_tag, latest_tag, next_tag, plan). run() is the thin caller: every git and gh
command goes through one runner function, so tests give it a fake."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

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


def next_tag(latest: str | None) -> str:
    v = parse_tag(latest) if latest else None
    if v is None:
        return "v0.1.0"
    return f"v{v[0]}.{v[1]}.{v[2] + 1}"


def plan(tags: dict[str, str], head: str, is_ancestor: Callable[[str, str], bool], on_main: bool) -> Plan:
    """tags: name -> commit. is_ancestor(a, b): a is b or a is reachable from b."""
    if not on_main:
        return Plan(None, "the commit is not on main")
    versions = {n: c for n, c in tags.items() if parse_tag(n)}
    for n, c in versions.items():
        if c == head:
            return Plan(None, f"the commit already has the tag {n}")
    latest = latest_tag(versions)
    if latest is not None and not is_ancestor(versions[latest], head):
        return Plan(None, f"the commit does not descend from {latest}: a newer run already tagged")
    return Plan(next_tag(latest))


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
            p = plan(tags, head, check, on_main=check(head, MAIN_REF))
            if p.tag is None:
                log(f"release-tag skipped: {p.reason}")
                return 0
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
