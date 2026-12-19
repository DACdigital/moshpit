"""The check script that keeps raw exception text out of responses and events in src/moshpit."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIST = "scripts/raw-exceptions-allowlist.txt"
REASONS = ("response", "event", "stored field", "comparison")


def _check(tree: Path) -> subprocess.CompletedProcess:
    return subprocess.run([str(ROOT / "scripts" / "check-raw-exceptions.sh"), str(tree)],
                          capture_output=True, text=True, timeout=60)


def _tree(tmp_path, files: dict[str, str], allow: str = "") -> Path:
    for rel, text in files.items():
        p = tmp_path / "src" / "moshpit" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / LIST).write_text(allow)
    return tmp_path


def _entry(path: str, line: str, reason: str = "response") -> str:
    return f"src/moshpit/{path} :: {line} :: {reason}\n"


def _src(name: str, line: str) -> str:
    return f"def f():\n    try:\n        work()\n    except Exception as {name}:\n        {line}\n"


ROUTE = _src("exc", 'return {"error": str(exc)}')
HIT = 'return {"error": str(exc)}'


def test_the_script_fails_on_a_route_that_returns_raw_exception_text(tmp_path):
    r = _check(_tree(tmp_path, {"routes.py": ROUTE}))
    assert r.returncode == 1
    assert "routes.py" in r.stdout


def test_the_script_passes_a_clean_tree(tmp_path):
    t = _tree(tmp_path, {"routes.py": _src("e", 'return {"error": {"code": "INTERNAL"}}')})
    assert _check(t).returncode == 0


def test_the_script_rejects_a_malformed_or_reasonless_allowlist_line(tmp_path):
    for bad in ("src/moshpit/routes.py\n", f"src/moshpit/routes.py :: {HIT}\n", _entry("routes.py", HIT, " ")):
        assert _check(_tree(tmp_path, {"routes.py": "x = 1\n"}, allow=bad)).returncode == 2


# Class: the allowlist key is the file plus the whole normalised line, counted. (name, files, allow, rc, stdout part)
_TWO = _src("exc", HIT) + _src("exc", HIT)
_KEY = [
    ("identical line is allowed", {"r.py": ROUTE}, _entry("r.py", HIT), 0, ""),
    ("a similar line is a new hit", {"r.py": ROUTE + _src("exc", 'return {"detail": str(exc)}')},
     _entry("r.py", HIT), 1, "detail"),
    ("a second copy of a listed line fails", {"r.py": _TWO}, _entry("r.py", HIT), 1, "r.py"),
    ("two listed copies allow two hits", {"r.py": _TWO}, _entry("r.py", HIT) * 2, 0, ""),
    ("an entry with no hit is stale", {"r.py": "x = 1\n"}, _entry("r.py", HIT), 1, "stale"),
    ("one listed copy too many is stale", {"r.py": ROUTE}, _entry("r.py", HIT) * 2, 1, "stale"),
    ("spacing is normalised", {"r.py": _src("exc", 'return  {"error":   str(exc)}')},
     _entry("r.py", HIT), 0, ""),
    ("the line number does not matter", {"r.py": "\n\n\n# note\n" + ROUTE}, _entry("r.py", HIT), 0, ""),
    ("the same line in another file is not covered", {"r.py": ROUTE, "o.py": ROUTE},
     _entry("r.py", HIT), 1, "o.py"),
]


@pytest.mark.parametrize("files,allow,rc,out", [c[1:] for c in _KEY], ids=[c[0] for c in _KEY])
def test_the_allowlist_key_is_file_and_normalised_line_counted(tmp_path, files, allow, rc, out):
    r = _check(_tree(tmp_path, files, allow))
    assert r.returncode == rc, r.stdout
    assert out in r.stdout


# Class: recall. Every shape for every name bound by `except ... as NAME`.
SHAPES = [
    "x = str({n})",
    "x = repr({n})",
    'x = f"failed: {{{n}}}"',
    'x = f"failed: {{{n}!r}}"',
    'x = f"failed: {{{n}!s}}"',
    "x = {n}.args",
    'x = "failed: %s" % {n}',
    'x = "failed: {{}}".format({n})',
    "x = traceback.format_exc()",
    "traceback.print_exc()",
]
NAMES = ["e", "ex", "exc", "err", "boom"]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("shape", SHAPES)
def test_the_script_catches_every_shape_for_every_except_name(tmp_path, shape, name):
    r = _check(_tree(tmp_path, {"r.py": _src(name, shape.format(n=name))}))
    assert r.returncode == 1 and "r.py" in r.stdout


def test_a_name_that_no_except_binds_is_not_a_hit(tmp_path):
    assert _check(_tree(tmp_path, {"r.py": "def f(boom):\n    return str(boom)\n"})).returncode == 0


def test_the_script_still_catches_detail_str(tmp_path):
    assert _check(_tree(tmp_path, {"r.py": "x = fail(detail=str(msg))\n"})).returncode == 1


# Class: precision. Lines that cannot reach a response are skipped.
SKIPPED = [
    'log.warning(f"failed: {e}")',
    'logger.error("failed: %s", str(e))',
    'self.log.info("failed %r", repr(e))',
    'logging.exception(f"failed: {e!r}")',
    'print(f"failed: {e}", file=sys.stderr)',
    'print(str(e), file=sys.stderr)',
    '# str(e) would leak here',
]
KEPT = [
    'return {"error": str(e)}',
    'print(str(e))',
    'catalog.add(str(e))',
    'x = f"{e}"  # log.info is not this line',
    'logs.append(str(e))',
    'self.log_lines.append(f"{e}")',
    'login_result.update(error=str(e))',
]


@pytest.mark.parametrize("line", SKIPPED)
def test_log_calls_stderr_prints_and_comments_are_skipped(tmp_path, line):
    assert _check(_tree(tmp_path, {"r.py": _src("e", line)})).returncode == 0


@pytest.mark.parametrize("line", KEPT)
def test_other_lines_are_still_hits(tmp_path, line):
    assert _check(_tree(tmp_path, {"r.py": _src("e", line)})).returncode == 1


# The real tree against the real allowlist.
def test_the_real_tree_passes_against_the_real_allowlist():
    r = _check(ROOT)
    assert r.returncode == 0, r.stdout


def test_every_real_allowlist_entry_has_a_specific_reason():
    entries = [ln for ln in (ROOT / LIST).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    assert entries
    for ln in entries:
        reason = ln.rsplit(" :: ", 1)[1]
        assert reason.startswith(REASONS), ln
        assert "to be scrubbed" not in reason, ln


def test_the_real_check_fails_when_one_real_entry_is_removed(tmp_path):
    lines = (ROOT / LIST).read_text().splitlines(keepends=True)
    first = next(i for i, ln in enumerate(lines) if ln.startswith("src/"))
    (tmp_path / "scripts").mkdir()
    (tmp_path / LIST).write_text("".join(lines[:first] + lines[first + 1:]))
    (tmp_path / "src").symlink_to(ROOT / "src")
    r = _check(tmp_path)
    assert r.returncode == 1
    assert re.match(r"src/moshpit/\S+\.py:\d+:", r.stdout)
