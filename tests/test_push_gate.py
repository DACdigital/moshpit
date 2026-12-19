"""The hard gate: no push, of a task branch or of main, unless the source is a moshpit-owned mirror agents cannot
write. No mirror exists yet, so both refuse even with a valid push config; the merge goes on locally."""

import pytest

from moshpit import audit
from moshpit.api import project_detail
from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_branch_delete import audit_actions, merged_flow
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import go, task_commit

REASON = "push needs the moshpit mirror"
NOTE = "pushing is off until the moshpit mirror lands"


@pytest.fixture(autouse=True)
def _mirror_exists():
    """Overrides the conftest fixture: here the real `mirror_source` runs, and there is no mirror."""
    yield


@pytest.fixture
def no_git(monkeypatch):
    """Any git call, and so any network call, fails the test."""
    def boom(*a, **kw):
        raise AssertionError(f"git ran: {a}")

    monkeypatch.setattr(push.subprocess, "run", boom)


def test_there_is_no_mirror_yet(env):
    assert push.mirror_source(env.project) is None


def test_the_task_push_refuses_with_a_valid_config(env):
    env.configure(branches=["main", "task/*"])
    task_commit(env)
    assert go(env) == {"ok": False, "outcome": "refused", "reason": REASON}


def test_the_task_push_writes_one_audit_row_and_reaches_no_remote(env):
    env.configure(branches=["main", "task/*"])
    task_commit(env)
    out = go(env)
    assert out["outcome"] == "refused" and out["reason"] == REASON
    assert run_git(env.bare, "branch", "--list", "task/*") == ""
    rows = [e for e in audit.list_events(env.conn, "p")[0] if e["action"] == "forge push"]
    assert [r["detail"] for r in rows] == [{"task": "T-1", "step": "push", "outcome": "refused", "reason": REASON}]


def test_the_main_push_refuses_with_a_valid_config_and_reaches_no_remote(env):
    env.configure()
    before = run_git(env.bare, "rev-parse", "main")
    sha = env.commit()
    out = env.run(sha)
    assert out["outcome"] == "refused" and out["reason"] == REASON
    assert run_git(env.bare, "rev-parse", "main") == before
    assert env.actions() == ["push refused"]
    assert env.bus.events[0]["outcome"] == "refused"


def test_the_main_push_checks_the_gate_before_any_git_call(env, no_git):
    env.configure()
    out = env.run("0" * 40)
    assert out["outcome"] == "refused" and out["reason"] == REASON


def test_the_task_push_checks_the_gate_before_any_git_call(env, no_git):
    env.configure(branches=["task/*"])
    out = go(env)
    assert out["outcome"] == "refused" and out["reason"] == REASON


def test_without_a_push_config_the_main_push_stays_off(env):
    assert env.run(env.commit())["outcome"] == "off"
    assert env.actions() == []


def test_the_merge_completes_locally_with_a_push_config(build_flow, tmp_path, data_dir):
    f = build_flow
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True)
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done"
    assert m["branches"] == {"local": "deleted"}
    assert run_git(bare, "branch", "--list", "main") == ""  # main never reached the remote
    assert audit_actions(f).count("push refused") == 1


def test_the_project_page_shows_one_note_when_a_push_config_exists(env):
    env.configure()
    d = project_detail(env.conn, "p", env.dir)
    assert d["push_note"] == NOTE


def test_the_project_page_has_no_note_without_a_push_config(env):
    d = project_detail(env.conn, "p", env.dir)
    assert d["push_note"] is None


def test_the_note_goes_away_when_a_mirror_exists(env, monkeypatch):
    env.configure()
    monkeypatch.setattr(push, "mirror_source", lambda project: env.repo)
    assert project_detail(env.conn, "p", env.dir)["push_note"] is None


def test_the_remote_branch_delete_checks_the_gate_before_any_git_call(env, no_git):
    env.configure(branches=["main", "task/*"])
    out = push.delete_remote_branch(env.conn, env.project, "task/T-1", actor_type="human", actor_id="h")
    assert out["outcome"] == "refused" and out["reason"] == REASON
    rows = [e for e in audit.list_events(env.conn, "p")[0] if e["action"] == "remote branch delete refused"]
    assert len(rows) == 1 and rows[0]["detail"]["reason"] == REASON


# Every public function of push.py that reaches a push or ls-remote must check the gate. A new one fails
# test_every_public_push_function_is_gated_and_tested until it is added here with its own gate test.
GATE_TESTS = {
    "push_after_merge": test_the_main_push_checks_the_gate_before_any_git_call,
    "push_task_branch": test_the_task_push_checks_the_gate_before_any_git_call,
    "delete_remote_branch": test_the_remote_branch_delete_checks_the_gate_before_any_git_call,
}


def _push_module_functions():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(push))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    calls = {name: {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
             for name, fn in funcs.items()}
    return funcs, calls


def _reach(calls, start, stop=()):
    seen, todo = set(), [start]
    while todo:
        for callee in calls.get(todo.pop(), ()):
            if callee in calls and callee not in seen and callee not in stop:
                seen.add(callee)
                todo.append(callee)
    return seen


def test_every_public_push_function_is_gated_and_tested():
    funcs, calls = _push_module_functions()
    network = {"_net_opts"}
    public = [n for n in funcs if not n.startswith("_")]
    reaching = {n for n in public if (calls[n] & network) or any(calls[m] & network for m in _reach(calls, n))}
    assert reaching == set(GATE_TESTS), "a public push function needs a gate test in GATE_TESTS"
    for name in reaching:
        chain = {name} | _reach(calls, name)
        assert any("mirror_source" in calls[m] for m in chain), f"{name} never checks mirror_source"


