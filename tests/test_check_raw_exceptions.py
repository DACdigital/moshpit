"""The check script that keeps raw exception text out of responses and events in src/moshpit."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _check(tree: Path) -> subprocess.CompletedProcess:
    return subprocess.run([str(ROOT / "scripts" / "check-raw-exceptions.sh"), str(tree)],
                          capture_output=True, text=True)


def _tree(tmp_path, files: dict[str, str], allow: str = "") -> Path:
    for rel, text in files.items():
        p = tmp_path / "src" / "moshpit" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "raw-exceptions-allowlist.txt").write_text(allow)
    return tmp_path


ROUTE = ('def route():\n'
         '    try:\n'
         '        return work()\n'
         '    except Exception as exc:\n'
         '        return {"error": str(exc)}\n')


def test_the_script_fails_on_a_route_that_returns_raw_exception_text(tmp_path):
    r = _check(_tree(tmp_path, {"routes.py": ROUTE}))
    assert r.returncode == 1
    assert "routes.py" in r.stdout


def test_the_script_passes_a_clean_tree(tmp_path):
    t = _tree(tmp_path, {"routes.py": 'def route():\n    try:\n        return work()\n'
                                      '    except Internal as e:\n        return {"error": {"code": "INTERNAL"}}\n'})
    assert _check(t).returncode == 0


@pytest.mark.parametrize("code", [
    'x = {"error": str(e)}\n',
    'x = {"error": str(exc)}\n',
    'x = {"error": str(err)}\n',
    'x = {"error": str(error)}\n',
    'x = {"error": repr(exc)}\n',
    'x = f"{e}"\n',
    'x = f"{exc}"\n',
    'x = f"{err}"\n',
    'x = fail(detail=str(msg))\n',  # only the detail=str( pattern catches this one
])
def test_the_script_catches_every_pattern(tmp_path, code):
    r = _check(_tree(tmp_path, {"routes.py": code}))
    assert r.returncode == 1 and "routes.py" in r.stdout


def test_the_script_passes_an_allowlisted_hit(tmp_path):
    t = _tree(tmp_path, {"routes.py": ROUTE},
              allow="# comment\nsrc/moshpit/routes.py:str(exc): existing, to be scrubbed\n")
    assert _check(t).returncode == 0


def test_the_script_fails_on_a_new_pattern_in_an_allowlisted_file(tmp_path):
    """The allowlist is per pattern, not per file: a second raw-exception shape in the same file still fails."""
    t = _tree(tmp_path, {"routes.py": ROUTE.replace('str(exc)', 'f"{exc}"')},
              allow="src/moshpit/routes.py:str(exc): existing, to be scrubbed\n")
    r = _check(t)
    assert r.returncode == 1 and "routes.py" in r.stdout


def test_the_script_rejects_a_malformed_allowlist_line(tmp_path):
    t = _tree(tmp_path, {"routes.py": "x = 1\n"}, allow="src/moshpit/routes.py\n")
    assert _check(t).returncode == 2