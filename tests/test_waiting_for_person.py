"""The home card counts what waits for a person as the screens that list it do."""

from moshpit.gates import approvals
from tests.run_env import Env


def test_a_merge_to_retry_counts_as_an_approval(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    try:
        row = {"status": "approved", "mode": "human", "gate": "merge", "payload": {}, "merge_retry": True}
        monkeypatch.setattr(approvals, "list_approvals", lambda conn, pid, **kwargs: [row] if kwargs["waiting"] else [])
        assert approvals.waiting_for_person(env.conn, "demo") == {"approvals": 1, "questions": 0, "proposals": 0}
    finally:
        env.close()
