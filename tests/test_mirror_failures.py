"""Every failure of the mirror module leaves it as a fixed category with a fixed text: no raw exception, no host
path. One table over every public entry, one over every error the runner has, and one over every `raise`."""

import ast
import inspect
import logging
import os
from pathlib import Path

import pytest

from moshpit import gitsafe, mirror, mirror_remote

PID = "toy"
MAIN = "main"


@pytest.fixture
def data(tmp_path) -> Path:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    mirror.create(d, PID, MAIN, repo_path=None)
    return d


def _fixed(err: mirror.MirrorUnavailable, tmp_path: Path, category: str) -> None:
    assert err.category == category
    assert str(err) == mirror.MESSAGES[category] and str(tmp_path) not in str(err)
    assert err.__cause__ is None and (err.__context__ is None or err.__suppress_context__)


def _loop(tmp_path: Path) -> Path:
    (tmp_path / "l1").symlink_to(tmp_path / "l2")
    (tmp_path / "l2").symlink_to(tmp_path / "l1")
    return tmp_path / "l1"


def _enter(cm):
    with cm:
        pytest.fail("the body must not run")


ENTRIES = {
    "create": lambda d, repo: mirror.create(d, "new", MAIN, repo_path=repo),
    "locks": lambda d, repo: _enter(mirror.locks(d, PID)),
    "opened": lambda d, repo: _enter(mirror.opened(d, PID, MAIN)),
    "push_lock": lambda d, repo: _enter(mirror.push_lock(d, PID)),
    "mirror_path": lambda d, repo: mirror.mirror_path(d, PID),
    "lock_path": lambda d, repo: mirror.lock_path(d, PID),
}
ROWS = [
    *((entry, "data-nul", "unreadable") for entry in ("create", "locks", "opened", "push_lock")),
    *((entry, "data-none", "unreadable") for entry in ENTRIES),
    ("create", "repo-loop", "unreadable"),
    ("create", "repo-under-a-loop", "unreadable"),
    ("create", "repo-nul", "unreadable"),
    ("create", "repo-not-a-path", "unreadable"),
]


@pytest.mark.parametrize("entry,failure,category", ROWS, ids=[f"{r[0]}-{r[1]}" for r in ROWS])
def test_an_odd_input_is_a_fixed_category(entry, failure, category, data, tmp_path):
    arg = {"data-nul": str(data) + "\0", "data-none": None}.get(failure, data)
    repo = {"repo-loop": lambda: _loop(tmp_path), "repo-under-a-loop": lambda: _loop(tmp_path) / "below",
            "repo-nul": lambda: "a\0b", "repo-not-a-path": lambda: 5}.get(failure, lambda: None)()
    with pytest.raises(mirror.MirrorUnavailable) as e:
        ENTRIES[entry](arg, repo)
    _fixed(e.value, tmp_path, category)


@pytest.mark.parametrize("arg", ["nul", None], ids=["data-nul", "data-none"])
def test_status_never_raises(arg, data):
    bad = str(data) + "\0" if arg else None
    assert mirror.status(bad, PID, MAIN) == mirror.Status("refused", "unreadable")


def test_the_table_names_every_public_function():
    public = {n for n, f in vars(mirror).items()
              if not n.startswith("_") and inspect.isfunction(f) and f.__module__ == mirror.__name__}
    assert public == set(ENTRIES) | {"status", "refusals"}


def _lock_fd(data: Path) -> int:
    lock = os.path.realpath(mirror.lock_path(data, PID))
    for fd in os.listdir("/proc/self/fd"):
        if os.path.realpath(f"/proc/self/fd/{fd}") == lock:
            return int(fd)
    raise AssertionError("the lock file is not open")


@pytest.mark.parametrize("entry", ["locks", "opened"])
def test_a_failure_while_unlocking_is_a_fixed_category(entry, data, tmp_path):
    cm = mirror.locks(data, PID) if entry == "locks" else mirror.opened(data, PID, MAIN)
    with pytest.raises(mirror.MirrorUnavailable) as e, cm:
        os.close(_lock_fd(data))
    _fixed(e.value, tmp_path, "unreadable")


@pytest.mark.parametrize("entry", ["locks", "opened"])
def test_the_bodys_own_error_passes_through(entry, data):
    cm = mirror.locks(data, PID) if entry == "locks" else mirror.opened(data, PID, MAIN)
    with pytest.raises(ValueError, match="the body's"), cm:
        raise ValueError("the body's")


@pytest.mark.parametrize("entry", ["locks", "opened"])
def test_a_second_open_in_the_same_thread_is_refused_not_a_hang(entry, data, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(data)  # the same lock file by another spelling
    open_files = len(os.listdir("/proc/self/fd"))
    for again in (data, alias):
        with mirror.locks(data, PID):
            with pytest.raises(mirror.MirrorUnavailable) as e:
                _enter(mirror.locks(again, PID) if entry == "locks" else mirror.opened(again, PID, MAIN))
            _fixed(e.value, tmp_path, "nested")
    assert len(os.listdir("/proc/self/fd")) == open_files  # a refused open closes what it opened
    with mirror.opened(data, PID, MAIN):  # nothing is left marked as open
        pass


def test_another_mirror_may_be_opened_inside(data):
    mirror.create(data, "other", MAIN, repo_path=None)
    with mirror.locks(data, PID), mirror.opened(data, "other", MAIN):
        pass


def test_create_needs_the_repo_path_written_out():
    """A caller that forgets it must not silently get no overlap check: it has no default (mypy refuses the call)."""
    assert inspect.signature(mirror.create).parameters["repo_path"].default is inspect.Parameter.empty


def _error(cls: type) -> Exception:
    try:
        return cls()
    except TypeError:
        return cls("/host/secret/path")


RUNNER_ERRORS = sorted((c for c in vars(gitsafe).values()
                        if isinstance(c, type) and issubclass(c, gitsafe.RunnerError)), key=lambda c: c.__name__)
OTHERS = [OSError, ValueError, RuntimeError, TypeError, KeyError, FileNotFoundError]


@pytest.mark.parametrize("cls", RUNNER_ERRORS + OTHERS, ids=lambda c: c.__name__)
def test_every_error_the_runner_or_python_can_raise_becomes_a_known_category(cls, tmp_path):
    with pytest.raises(mirror.MirrorUnavailable) as e, mirror.refusals():
        raise _error(cls)
    assert e.value.category in mirror.MESSAGES
    _fixed(e.value, tmp_path, e.value.category)
    assert "/" not in str(e.value).replace("refs/", "").replace("task/", "")


def test_the_log_names_the_type_of_a_hidden_error_and_nothing_of_its_text(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(mirror.MirrorUnavailable), mirror.refusals():
        raise KeyError("/host/secret/path")
    assert "KeyError" in caplog.text and "secret" not in caplog.text


def test_a_refusal_with_a_category_of_its_own_is_not_logged_as_hidden(data, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(mirror.MirrorUnavailable):
        mirror.create(data, PID, MAIN, repo_path=None)  # it exists
    assert caplog.text == ""


FIXED_ERRORS = {"MirrorUnavailable", "RemoteUnavailable", "RemoteFailed", "kind", "bad"}


def _raises(module):
    for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
        if isinstance(node, ast.Raise) and node.exc is not None:
            yield node


@pytest.mark.parametrize("module", [mirror, mirror_remote], ids=["mirror", "mirror_remote"])
def test_every_raise_is_a_fixed_category(module):
    found = list(_raises(module))
    assert found
    for node in found:
        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        assert isinstance(exc, ast.Name) and exc.id in FIXED_ERRORS, f"line {node.lineno}"
        if isinstance(node.exc, ast.Call) and node.exc.args and isinstance(node.exc.args[0], ast.Constant) \
                and isinstance(node.exc.args[0].value, str):  # RemoteFailed starts with an exit code
            assert node.exc.args[0].value in mirror.MESSAGES, f"line {node.lineno}"
