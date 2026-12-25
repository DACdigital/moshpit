"""The limit of the runs list (`list_runs_data`, what the runs route answers with): it is honoured, a limit at or
below zero still gives one row and a limit above 500 is capped at 500.

The runs are inserted straight into the database: the limit is a question of the list query, not of starting runs.
The `env` fixture is the one of tests/test_runs.py, reused unchanged."""

import pytest

from moshpit import db
from moshpit.runs.routes import list_runs_data
from tests.test_runs import env  # noqa: F401  (env is a fixture)


def add_runs(env, count):
    """`count` finished runs of agent A-05, each started a minute after the one before."""
    agent = env.agent("A-05")["id"]
    for n in range(1, count + 1):
        started = f"2026-01-01T{n // 60:02d}:{n % 60:02d}:00"
        env.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                         " VALUES ('demo', ?, ?, ?, 'build', 'finished', ?, ?)",
                         (f"A-05.{n}", db.new_uid(), agent, started, started))
    env.conn.commit()


def test_the_limit_honours_the_newest_rows(env):
    add_runs(env, 5)
    items = list_runs_data(env.mgr, "demo", limit=3)["items"]
    assert [r["id"] for r in items] == ["A-05.5", "A-05.4", "A-05.3"]  # newest first, only the three asked for


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_at_or_below_zero_gives_one_row(env, limit):
    add_runs(env, 5)
    items = list_runs_data(env.mgr, "demo", limit=limit)["items"]
    assert [r["id"] for r in items] == ["A-05.5"]  # one row, the newest: never zero


def test_a_limit_above_500_is_capped_at_500_rows(env):
    add_runs(env, 501)
    items = list_runs_data(env.mgr, "demo", limit=600)["items"]
    assert len(items) == 500  # capped at 500 of the 501 that exist, not the 600 asked for
    assert items[0]["id"] == "A-05.501" and items[-1]["id"] == "A-05.2"  # the newest 500: the oldest is out
