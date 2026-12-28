"""The sandbox keeps every data dir and database it was told to protect for the life of the process. A server has one of
each; a test run has a new one per app. Each command then pays for all of them, so late in a long run a test that
starts many commands runs out of its wait. What one test registers must be gone in the next."""

import sqlite3

import pytest

from moshpit import sandbox


@pytest.fixture(scope="module")
def left(tmp_path_factory):
    """A data dir and a database with one seat. They outlive the test that registers them, so that the next test would
    still see both."""
    root = tmp_path_factory.mktemp("left")
    db = root / "data" / "moshpit.db"
    db.parent.mkdir()
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE user (claude_config_dir TEXT)")
    c.execute("INSERT INTO user VALUES (?)", (str(root / "seat"),))
    c.commit()
    c.close()
    return root


def _hidden_under(root) -> list:
    return [p for p in sandbox.secret_paths(None) if p.is_relative_to(root.resolve())]


@pytest.mark.parametrize("turn", ["first", "second"])
def test_what_one_test_registers_is_gone_in_the_next(left, turn):
    assert _hidden_under(left) == []
    sandbox.protect(left / "data", left / "data" / "moshpit.db")
    hidden = _hidden_under(left)
    assert left.resolve() / "data" in hidden  # the registration itself works, in the test that made it
    assert any(p.is_relative_to(left.resolve() / "seat") for p in hidden)
