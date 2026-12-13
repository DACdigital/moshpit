"""MOSH-94: the load warning repeats in every response but is logged once per project."""

import logging

import pytest

from moshpit.gates.client import EngineGate
from moshpit.runs import routes
from moshpit.runs.routes import usage_by_role
from tests.run_env import Env


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    e.mgr.gate = EngineGate(e.db_path, e.bus)
    routes._load_warned.clear()  # the dedup set is module level and survives tests; keep this test isolated
    yield e
    e.close()


def test_the_load_warning_is_in_both_responses_but_logged_once(env, caplog):
    y = env.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "lead:\n  avg_context_max: -5\n")

    with caplog.at_level(logging.WARNING):
        r1 = usage_by_role(env.mgr, "demo")
        r2 = usage_by_role(env.mgr, "demo")

    assert len(r1["warnings"]) == 1 and len(r2["warnings"]) == 1
    for w in (r1["warnings"][0], r2["warnings"][0]):
        assert "project.yaml" in w  # the first load problem is surfaced
    records = [r for r in caplog.records if r.name == "moshpit.runs" and r.levelno == logging.WARNING]
    assert len(records) == 1  # the Runs page polls; the log must not fill up