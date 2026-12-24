"""Temporary measurement, not for merging: per test, its seconds and what it started (git, a browser, or a program
that could run git itself), one JSON line each in $GIT_USE_DIR."""

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

GIT = re.compile(r"(?:^|[\s;&|(`/])git(?:\s|$)")
BROWSER = re.compile(r"chrom|playwright|headless_shell")
MAY_RUN_GIT = re.compile(r"^(?:python[\d.]*|sh|bash|uv|env|node|make)$|\.(?:sh|py)$")
EVENTS = {"subprocess.Popen": 1, "os.posix_spawn": 1, "os.exec": 1, "os.system": 0}  # where the argv is
_current: set[str] | None = None


def kinds(argv) -> set[str]:
    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = os.fsdecode(argv).split()
    words = [os.fsdecode(a) for a in argv if isinstance(a, (str, bytes, os.PathLike))]
    found = set()
    if any(GIT.search(w) for w in words):
        found.add("git")
    if any(BROWSER.search(w) for w in words):
        found.add("browser")
    elif words and MAY_RUN_GIT.search(os.path.basename(words[0])):
        found.add("child")
    return found


def _hook(event: str, args: tuple) -> None:
    if _current is None or event not in EVENTS:
        return
    try:
        _current.update(kinds(args[EVENTS[event]]))
    except (TypeError, ValueError, IndexError):
        _current.add("unreadable")


sys.addaudithook(_hook)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item):
    global _current
    _current = set()
    start = time.monotonic()  # noqa: TID251
    yield
    line = {"id": item.nodeid, "s": round(time.monotonic() - start, 3), "started": sorted(_current)}  # noqa: TID251
    _current = None
    folder = Path(os.environ["GIT_USE_DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"gituse-{os.getpid()}.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(line) + "\n")
