"""Cuts the files of a commit into areas, by folder and without a model. A pure function: nothing is read or run.

Every file ends up in exactly one area or in `left_out` with the reason. Tests are set aside first and then go to the
area of what they test, so they do not count against the size of an area."""

import heapq
import itertools
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from moshpit.flow.attach import is_env_file

MAX_AREAS = 12
MAX_SOURCE = 150  # source files of one area; a folder over it is split
SMALL = 30  # an area under this is joined with a neighbour
MAX_JOINED_GROUPS = 400  # over this many groups the neighbour join is skipped: it scans every group at every step
MAX_FILE = 200_000  # bytes
TESTS = "tests"

_KINDS = {"picture": "png jpg jpeg gif webp bmp ico svg avif tif tiff", "font": "woff woff2 ttf otf eot"}
_SUFFIXES = {ext: reason for reason, exts in _KINDS.items() for ext in exts.split()}
_LOCKS = frozenset(("uv.lock poetry.lock Pipfile.lock package-lock.json npm-shrinkwrap.json yarn.lock pnpm-lock.yaml "
                    "bun.lock bun.lockb Cargo.lock Gemfile.lock composer.lock go.sum").split())
# `build`, `out` and `target` are not here: in some projects they hold source
_VENDORED = frozenset("node_modules vendor third_party dist generated __pycache__ .venv .next .yarn".split())
_GENERATED = re.compile(r"\.min\.(js|css)$|\.map$|_pb2(_grpc)?\.pyi?$")
_TEST_DIRS = frozenset("tests test __tests__ spec".split())
_TEST_NAME = re.compile(r"^test_(?P<a>.+)$|^(?P<b>.+?)[._-](?P<kind>test|spec)$")
_DOCS = frozenset("md mdx markdown rst adoc".split())  # never a test
_DATA = frozenset("json yaml yml txt".split())  # in these `spec` means a specification, not a test
_TEST_DATA = frozenset(("fixtures", "cassettes"))  # unless they lie in such a folder


@dataclass
class _Group:
    folders: tuple[str, ...]  # "" is the top folder
    files: list[str]  # source files
    splittable: bool = True


def why_left_out(path: str, mode: str, size: int) -> str | None:
    """Why a file is not read, or None."""
    *folders, name = path.split("/")
    if mode == "120000":
        return "link"
    if mode == "160000":
        return "submodule"
    if is_env_file(path):
        return "settings with secrets"
    if _VENDORED.intersection(folders) or _GENERATED.search(name):
        return "vendored or generated"
    if name in _LOCKS:
        return "lock file"
    if kind := _SUFFIXES.get(name.rpartition(".")[2].lower() if "." in name else ""):
        return kind
    return "over 200 KB" if size > MAX_FILE else None


def _stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rpartition(".")[0] or name


def _is_test(path: str) -> bool:
    *folders, name = path.split("/")
    ext = name.rpartition(".")[2].lower()
    if ext in _DOCS:
        return False
    dirs, named = _TEST_DIRS, _TEST_NAME.match(_stem(path))
    if ext in _DATA:
        if not _TEST_DATA.intersection(folders):
            dirs = dirs - {"spec"}
        named = None if named and named["kind"] == "spec" else named
    return bool(dirs.intersection(folders) or named)


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _split(group: _Group) -> list[_Group]:
    """The subfolders of a one-folder group, and its own files. A flat folder comes back as it is, not to be split."""
    [folder], files = group.folders, group.files
    while True:
        prefix = f"{folder}/" if folder else ""
        parts: dict[str, list[str]] = {}
        for path in files:
            head, slash, _ = path.removeprefix(prefix).partition("/")
            parts.setdefault(prefix + head if slash else folder, []).append(path)
        if len(parts) != 1 or folder in parts:
            break
        [folder] = parts  # one subfolder and nothing else: look inside it
    return [_Group((name,), inside, splittable=name != folder) for name, inside in parts.items()]


def _parent(group: _Group) -> set[str]:
    return {_folder(f) for f in group.folders}


def _join(groups: list[_Group], a: _Group, b: _Group) -> None:
    groups.remove(a)
    groups.remove(b)
    groups.append(_Group(tuple(sorted(a.folders + b.folders)), sorted(a.files + b.files), splittable=False))


def _by_size(groups: Iterable[_Group]) -> list[_Group]:
    return sorted(groups, key=lambda g: (len(g.files), g.folders))


def _join_small(groups: list[_Group]) -> None:
    while True:
        for small in _by_size(g for g in groups if len(g.files) < SMALL):
            fitting = [g for g in groups if g is not small and len(g.files) + len(small.files) <= MAX_SOURCE]
            if fitting:  # a sibling before any other
                _join(groups, small, min(_by_size(fitting), key=lambda g: not _parent(g) & _parent(small)))
                break
        else:
            return


def _merge_to_limit(groups: list[_Group]) -> None:
    """Merge the smallest groups until the area limit holds. A heap, so a merge costs one look at the smallest, not
    one scan of every group: thousands of folders stay fast. The folder tuples are unique among the groups, so the
    same order as `_by_size` comes out."""
    if len(groups) <= MAX_AREAS:
        return
    seq = itertools.count()
    heap = [(len(g.files), g.folders, next(seq), g) for g in groups]
    heapq.heapify(heap)
    while len(heap) > MAX_AREAS:
        a, b = heapq.heappop(heap)[3], heapq.heappop(heap)[3]
        folders = tuple(sorted(a.folders + b.folders))
        heapq.heappush(heap, (len(a.files) + len(b.files), folders, next(seq),
                              _Group(folders, sorted(a.files + b.files), splittable=False)))
    groups[:] = [entry[3] for entry in heap]


def _cut_source(files: list[str]) -> list[_Group]:
    if not files:
        return []
    groups = [_Group(("",), files)]
    while True:  # every large folder, also past the area limit: the joins below bring the count back
        large = [g for g in groups if g.splittable and len(g.files) > MAX_SOURCE]
        if not large:
            break
        largest = _by_size(large)[-1]
        groups.remove(largest)
        groups += _split(largest)
    if 1 < len(groups) <= MAX_JOINED_GROUPS:
        _join_small(groups)
    _merge_to_limit(groups)
    return groups


def _name(group: _Group) -> str:
    """The group's own folder names it, so a cut area is named by the folder it was cut into and not by where its files
    happen to lie. Only the top-level group (folder "") has no folder of its own: it is named by its files' folders."""
    own = sorted({f for f in group.folders if f})
    names = own if own else sorted({_folder(p) for p in group.files if _folder(p)})
    if not names:
        return "Project files"
    if len(names) > 2:
        return f"{names[0]}, {names[1]} and {len(names) - 2} more"
    return " and ".join(names)


def _places(groups: list[_Group]) -> tuple[dict[str, int], dict[str, int]]:
    """Folder -> group and file name without its suffix -> group, of the source files."""
    under: dict[str, Counter[int]] = {}
    stems: dict[str, int] = {}
    for n, group in enumerate(groups):
        for path in group.files:
            stems.setdefault(_stem(path), n)
            folder = _folder(path)
            while folder:
                under.setdefault(folder, Counter())[n] += 1
                folder = _folder(folder)
    return {folder: count.most_common(1)[0][0] for folder, count in under.items()}, stems


def _tested(path: str, folders: dict[str, int], stems: dict[str, int]) -> int | None:
    """The group of the code a test file tests, by folder or name."""
    own = "/".join(p for p in _folder(path).split("/") if p not in _TEST_DIRS)
    if own in folders:  # beside its code
        return folders[own]
    stem = _stem(path)
    if named := _TEST_NAME.match(stem):
        stem = named["a"] or named["b"]
    if stem in stems:
        return stems[stem]
    while own:  # tests/billing tests src/billing
        for folder in sorted(folders, key=len):
            if folder.endswith(f"/{own}"):
                return folders[folder]
        own = _folder(own)
    return None


def _assign(tests: list[str], groups: list[_Group]) -> dict[int | None, list[str]]:
    """The test files of each group; under None those that match no code."""
    folders, stems = _places(groups)
    tested: dict[int | None, list[str]] = {}
    for path in tests:
        tested.setdefault(_tested(path, folders, stems), []).append(path)
    return tested


def cut(files: Mapping[str, tuple[str, int]]) -> dict[str, Any]:
    """`files`: path -> (git mode, size in bytes) of every file of a commit. Returns `areas`, each with its `name`, its
    `files` and the counts `source` and `tests`, and `left_out`, pairs of path and reason."""
    left_out: list[tuple[str, str]] = []
    source: list[str] = []
    tests: list[str] = []
    for path, (mode, size) in sorted(files.items()):
        if reason := why_left_out(path, mode, size):
            left_out.append((path, reason))
        else:
            (tests if _is_test(path) else source).append(path)
    groups = _cut_source(source)
    tested = _assign(tests, groups)
    if None in tested and len(groups) >= MAX_AREAS:  # the area of the other tests needs a place of its own
        _join(groups, *_by_size(groups)[:2])
        tested = _assign(tests, groups)
    areas = [{"name": _name(g), "files": sorted(g.files + tested.get(n, [])), "source": len(g.files),
              "tests": len(tested.get(n, []))} for n, g in enumerate(groups)]
    if other := tested.get(None):
        areas.append({"name": TESTS, "files": other, "source": 0, "tests": len(other)})
    return {"areas": sorted(areas, key=lambda a: a["name"]), "left_out": left_out}
