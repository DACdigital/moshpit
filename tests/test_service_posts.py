"""The runner that the app gives to every call to a git host asks for a stop first. No app and no network: fast."""

from types import SimpleNamespace

import pytest

from moshpit import db
from moshpit.flow.service import FlowService
from moshpit.integrations import forge, task_push
from tests.test_post_guard import HOLDS


@pytest.fixture
def host(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    conn.commit()
    flow, calls = FlowService(path, None, lambda: None), []
    flow.pr_runner = lambda argv, **k: calls.append(argv)
    yield SimpleNamespace(conn=conn, calls=calls, run=lambda tid="T-1": flow._run_unless_stopped("p", tid)(["gh", "x"]))
    conn.close()


@pytest.mark.parametrize(("hold", "lift"), HOLDS.values(), ids=HOLDS)
def test_no_call_to_the_host_starts_while_a_stop_holds(host, hold, lift):
    host.run()
    hold(host.conn, "p", "T-1")
    host.conn.commit()
    with pytest.raises(forge.Stopped):
        host.run()
    assert len(host.calls) == 1
    lift(host.conn, "p", "T-1")
    host.conn.commit()
    host.run()
    assert len(host.calls) == 2


def test_the_stop_of_one_task_lets_the_calls_of_another_through(host):
    HOLDS["task stopped"][0](host.conn, "p", "T-2")
    host.conn.commit()
    host.run()
    assert len(host.calls) == 1


def test_without_push_settings_no_task_is_said_to_add_nothing(host):
    project = {"id": "p", "main_branch": "main"}
    assert task_push.adds_nothing(host.conn, project, {"id": "T-1"}, "a" * 40, None) is False
