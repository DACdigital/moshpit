"""The builder prompt, one guard at a time. Each row fails if the guard it names is removed."""

import json
from pathlib import Path

import pytest

from moshpit.flow.builder_prompt import builder_prompt, merge_main, update_hint
from tests.run_env import Env

HOME = str(Path.home()).rstrip("/")
SCENARIOS = [{"id": "S1", "title": "Adds", "covers": [1], "given": "two numbers", "when": "the user adds them",
              "then": f"the sum is saved to {HOME}/scenario-secret.txt"}]


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def review(env, tid, verdict, summary="the summary", findings=(), uid="r1"):
    env.conn.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                     " VALUES ('demo', ?, ?, NULL, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
                     (uid, tid, verdict, summary, json.dumps(list(findings))))
    env.conn.commit()


def scenarios(env, tid, status="approved"):
    env.conn.execute("UPDATE task SET item_id = 'R-1' WHERE project_id = 'demo' AND id = ?", (tid,))
    env.conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, path, updated_at)"
                     " VALUES ('demo', 'R-1', ?, ?, '.moshpit/scenarios/R-1.md', '2026-01-01T00:00:00Z')",
                     (status, json.dumps(SCENARIOS)))
    env.conn.commit()


def prompt(env, tid, **kw):
    task = dict(env.conn.execute("SELECT * FROM task WHERE project_id = 'demo' AND id = ?", (tid,)).fetchone())
    return builder_prompt(env.conn, task, **kw)


def test_paths_in_a_review_a_note_and_the_scenarios_do_not_reach_the_prompt(env):
    tid = env.task(status="building")
    scenarios(env, tid)
    review(env, tid, "changes", f"see {HOME}/summary-secret.txt",
           [{"severity": "blocking", "file": "a.py", "line": 1, "text": f"read {HOME}/finding-secret.txt"}])
    text = prompt(env, tid, note=f"restart, log in {HOME}/note-secret.txt")
    assert HOME not in text
    for name in ("summary", "finding", "note", "scenario"):
        assert f"~/{name}-secret.txt" in text


def test_a_long_summary_is_cut(env):
    tid = env.task(status="building")
    review(env, tid, "changes", "s" * 3000, [{"severity": "blocking", "file": "a.py", "line": 1, "text": "x"}])
    text = prompt(env, tid)
    assert "s" * 500 in text and "s" * 501 not in text


def test_old_findings_say_they_come_from_the_last_review(env):
    tid = env.task(status="building")
    review(env, tid, "changes", "sum", [{"severity": "nit", "file": "a.py", "line": 1, "text": "tidy"}])
    assert "from the last review" in prompt(env, tid)


def test_an_unknown_severity_sorts_before_the_known_ones(env):
    tid = env.task(status="building")
    review(env, tid, "changes", "sum", [{"severity": "nit", "file": "a.py", "line": 1, "text": "known one"},
                                        {"severity": "weird", "file": "b.py", "line": 1, "text": "odd one"}])
    text = prompt(env, tid)
    assert text.index("odd one") < text.index("known one")


@pytest.mark.parametrize("status,reviewed,handoff,line", [
    ("ready", False, None, False),   # a first build
    ("ready", True, None, True),     # reviewed before: a later start
    ("building", False, None, True),  # a start of a task that is already building
    ("ready", False, "goal: x.", True),  # a handoff of an earlier session
])
def test_the_merge_line_is_given_to_every_start_but_the_first_build(env, status, reviewed, handoff, line):
    tid = env.task(status=status)
    if reviewed:
        review(env, tid, "approve", "ok")
    text = prompt(env, tid, handoff=handoff)
    assert (merge_main("main") in text) is line and (update_hint("main") in text) is not line


def test_a_note_alone_does_not_add_the_merge_line_to_a_first_build(env):
    tid = env.task(status="ready")
    text = prompt(env, tid, note="please hurry")
    assert "please hurry" in text and merge_main("main") not in text


def test_the_handoff_note_and_the_decisions_are_in_the_prompt(env):
    tid = env.task(status="building")
    text = prompt(env, tid, decisions="DECISION-BLOCK-1", handoff="goal: add(). done: stub.")
    assert "DECISION-BLOCK-1" in text
    assert "You continue earlier work of another session" in text and "goal: add(). done: stub." in text


@pytest.mark.parametrize("status,shown", [("approved", True), ("review", True), ("writing", False), ("skipped", False)])
def test_scenarios_are_given_only_when_the_set_is_in_review_or_approved(env, status, shown):
    tid = env.task(status="ready")
    scenarios(env, tid, status)
    assert ("the user adds them" in prompt(env, tid)) is shown


def test_the_builder_is_told_that_background_commands_end_with_the_run(env):
    assert "end with your run" in prompt(env, env.task(status="ready"))
