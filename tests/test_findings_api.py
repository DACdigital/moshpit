"""The person's list of shared findings on a project, and a drop by a person."""

import pytest

from tests.flow_env import run_git
from tests.test_team_findings import GOOD, flow  # noqa: F401  (flow is a fixture)

UI = {"origin": "http://127.0.0.1", "host": "127.0.0.1", "sec-fetch-site": "same-origin"}


def seed(f, fid, *, base=None, files="add.py", fact="f", state="active"):
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO team_finding (project_id, id, task_id, run_id, agent_id, fact, checked, files,"
                  " created_at, base_commit, state) VALUES ('demo', ?, 'T-1', 'r', 'a', ?, 'ran', ?, '2026-01-01',"
                  " ?, ?)", (fid, fact, f'["{files}"]', base, state))
        c.commit()


def listed(f):
    return {r["id"]: r for r in f.ok(f.get("/findings"))["findings"]}


def drop(f, fid, reason):
    return f.c.post(f"{f.p}/findings/{fid}/drop", json={"reason": reason}, headers=UI)


def test_the_list_says_the_state_of_each_finding(flow):  # noqa: F811
    head = run_git(flow.repo, "rev-parse", "HEAD")
    (flow.repo / "kept.py").write_text("x = 1\n")
    run_git(flow.repo, "add", "-A")
    run_git(flow.repo, "commit", "-q", "-m", "kept")
    kept = run_git(flow.repo, "rev-parse", "HEAD")
    seed(flow, "F-1", base=kept, files="kept.py")
    seed(flow, "F-2")
    seed(flow, "F-3", base=head, files="gone.py")
    seed(flow, "F-4", state="replaced")
    got = listed(flow)
    assert list(got) == ["F-3", "F-2", "F-1"]
    assert [r["state"] for r in got.values()] == ["stale", "not merged", "active"]
    assert got["F-1"] == {"id": "F-1", "task_id": "T-1", "fact": "f", "checked": "ran", "files": ["kept.py"],
                          "created_at": "2026-01-01", "state": "active", "reason": None, "dropped_by": None}


def test_a_person_drops_a_finding_with_a_reason(flow):  # noqa: F811
    seed(flow, "F-1", fact=GOOD["fact"])
    assert flow.ok(drop(flow, "F-1", "not true\nany more"))["id"] == "F-1"
    row = listed(flow)["F-1"]
    assert (row["state"], row["reason"], row["dropped_by"]) == ("dropped", "not true any more",
                                                                flow.c.app.state.actor)
    audit = flow.sql("SELECT * FROM audit_event WHERE action = 'dropped team finding'")
    assert [(a["actor_type"], a["actor_id"]) for a in audit] == [("human", row["dropped_by"])]


@pytest.mark.parametrize("fid,reason,status", [("F-1", "   ", 422), ("F-1", "x" * 151, 422), ("F-9", "why", 409)],
                         ids=["blank", "too-long", "unknown"])
def test_a_refused_drop_changes_nothing(flow, fid, reason, status):  # noqa: F811
    seed(flow, "F-1")
    assert drop(flow, fid, reason).status_code == status
    assert listed(flow)["F-1"]["state"] == "not merged"


def test_only_the_ui_may_drop(flow):  # noqa: F811
    seed(flow, "F-1")
    r = flow.c.post(flow.p + "/findings/F-1/drop", json={"reason": "no"},
                    headers={**UI, "origin": "http://evil.example"})
    assert r.status_code == 403 and listed(flow)["F-1"]["state"] == "not merged"


def test_an_unknown_project_is_not_found(flow):  # noqa: F811
    assert flow.c.get("/v1/projects/nope/findings").status_code == 404
