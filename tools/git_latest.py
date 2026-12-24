"""Does the `git matrix (latest)` check need a suite of its own, or is the pytest job's run already on the latest git?

decide: run in CI before the suites, on the runner image the pytest job uses. Reads the latest stable git of the
git-core PPA and this runner's git, and writes latest_suite=true|false and latest_version=X.Y.Z to $GITHUB_OUTPUT.
Whatever it cannot read means latest_suite=true: the suite runs.

same: run by the gate that relies on the pytest job. Each FILE holds the `git --version` lines one pytest part wrote.
Exit 0 only when every line of every file has the major.minor of --version; anything else is exit 1.

The match is on major.minor: a patch release apart counts as the same git.
"""

import argparse
import gzip
import http.client
import os
import re
import subprocess
import sys
import urllib.request
import zlib
from pathlib import Path

# the PPA for the container the git matrix installs the latest git in (Ubuntu 24.04)
PACKAGES = "https://ppa.launchpadcontent.net/git-core/ppa/ubuntu/dists/noble/main/binary-amd64/Packages.gz"
GITS = ("git", "/usr/bin/git")  # the one on PATH and the one the product pins


def ppa_version(index: str) -> str | None:
    """X.Y.Z of the package `git` in a Packages index, None when it is not there or not of that form."""
    for stanza in index.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line and line[0] != " ")
        if fields.get("Package") == "git":
            found = re.match(r"(?:\d+:)?(\d+\.\d+\.\d+)-", fields.get("Version", ""))
            return found.group(1) if found else None
    return None


def printed_version(line: str) -> str | None:
    found = re.fullmatch(r"git version (\d+\.\d+\.\d+)\S*", line.strip())
    return found.group(1) if found else None


def minor(version: str) -> list[str]:
    return version.split(".")[:2]


def read_ppa() -> str | None:
    try:
        with urllib.request.urlopen(PACKAGES, timeout=30) as response:
            return ppa_version(gzip.decompress(response.read()).decode("utf-8"))
    except (OSError, EOFError, ValueError, zlib.error, http.client.HTTPException) as e:
        print(f"git_latest: cannot read the PPA index: {type(e).__name__}", file=sys.stderr)
        return None


def runner_versions() -> list[str | None]:
    found: list[str | None] = []
    for git in GITS:
        try:
            done = subprocess.run([git, "--version"], capture_output=True, text=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            found.append(None)
            continue
        found.append(printed_version(done.stdout))
    return found


def decide() -> int:
    latest, runner = read_ppa(), runner_versions()
    same = latest is not None and all(v is not None and minor(v) == minor(latest) for v in runner)
    print(f"git_latest: PPA {latest}, this runner {runner}: "
          f"{'the pytest job covers the latest git' if same else 'run the latest suite'}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"latest_suite={'false' if same else 'true'}\nlatest_version={latest or ''}\n")
    return 0


def same(version: str, files: list[str]) -> int:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        print(f"git_latest: no latest version to compare with: {version!r}", file=sys.stderr)
        return 1
    ran: set[str] = set()
    for name in files:
        try:
            lines = Path(name).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as e:
            print(f"git_latest: cannot read {name}: {type(e).__name__}", file=sys.stderr)
            return 1
        found = [printed_version(line) for line in lines]
        if not found or any(v is None or minor(v) != minor(version) for v in found):
            print(f"git_latest: {name} does not show git {version}: {lines}", file=sys.stderr)
            return 1
        ran.update(v for v in found if v)
    said = f"relied on the pytest job: git {', '.join(sorted(ran))} (latest stable {version})"
    print(said)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(said + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("decide")
    compare = sub.add_parser("same")
    compare.add_argument("--version", required=True)
    compare.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    return decide() if a.command == "decide" else same(a.version, a.files)


if __name__ == "__main__":
    sys.exit(main())
